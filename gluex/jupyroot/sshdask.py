#!/usr/bin/env python3
#
# sshdask - python class that acts as a container of ROOT (see https://root.cern.ch)
#           histograms filled from a large collection of input files (ROOT trees, hddm
#           streams, or anything else a user function can read) by a temporary dask
#           cluster that it starts by ssh on a list of hosts. Users define the ROOT
#           histograms and the functions that fill them, as with hddmview and treeview;
#           the sshdask object runs the fill functions over the input files on the
#           cluster, one task per chunk of files, sums the histograms the tasks return
#           on the cluster itself, and caches the result in a local ROOT file for future
#           reference. Nothing has to be running on the hosts beforehand and nothing is
#           left behind: the dask scheduler runs inside the notebook kernel, and the
#           workers are started by ssh as the notebook user for the duration of one
#           fill_histograms call. Methods for displaying the histograms in a jupyter
#           notebook are also provided.
#           sshdask is intended to replace treeview and hddmview, which were built on an
#           older PROOF-style parallel data framework; it keeps their interface
#           (declare_histograms, fill_histograms, list_histograms, get, put, draw) and
#           their caching of the filled histograms in a ROOT file.
#
# author: richard.t.jones at uconn.edu (written with Claude)
# version: december 25, 2026 (1.1.2: asyncssh bounded below 2.22, since 2.24 and later need a
#          cryptography that breaks pyopenssl in conda; 1.1.1: ROOT thread safety in the workers,
#          interrupted fills stop their cluster, free ports on hosts behind NAT)
# notes: See "pydoc gluex.jupyroot.sshdask" for details of the API.
#        Tested with dask/distributed 2024.8.0, asyncssh 2.13.2 and 2.21.1, ROOT 6.40, python 3.9.
#        The workers need python, ROOT, dask, distributed and cloudpickle, but not this
#        module: its functions are sent to them by value.

import ROOT
import dask
import cloudpickle
import IPython.display
from dask.distributed import SpecCluster, Client, as_completed
from distributed.deploy.ssh import Worker as SSHWorker
from distributed.deploy.spec import ProcessInterface
from distributed.diagnostics.plugin import WorkerPlugin

import os
import re
import sys
import json
import time
import random
import socket
import atexit
import asyncio
import logging
import resource
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor

# the tasks run functions of this module; send them to the workers by value, so that the
# workers need not have this module installed
cloudpickle.register_pickle_by_value(sys.modules[__name__])

# clusters kept running between fill_histograms calls (enable_ssh_cluster(keep_alive=True)),
# shared by all sshdask objects with the same cluster settings
_running_clusters = {}


class sshdask:
   """
   Manages a user-defined collection of ROOT histograms in the form of user
   provided functions for declaring each histogram and filling it from the
   contents of the input files. Automatic means are provided for running the
   fill functions over the list of input files on a temporary dask cluster
   started by ssh on a list of hosts, and caching the result in a local ROOT
   file for quick access the next time it is requested. All histograms
   declared to a single sshdask object must fill from the same list of input
   files.

   Example (hddm input, fill function called once per hddm record):
      from gluex.jupyroot import sshdask
      sd = sshdask.sshdask(hddmfiles, "myview.root/hits", reader=sshdask.hddm_reader("hddm_s"))
      sd.enable_ssh_cluster("worker[01-40]", workers_per_host=16)
      sd.declare_histograms("start counter", start_hits_hinit, start_hits_hfill)
      sd.fill_histograms()
      sd.draw([['hsc', 'hdEsc']])

   Example (ROOT tree input read with RDataFrame, fill function called once per
   chunk of files with the list of files in the chunk):
      sd = sshdask.sshdask(rootfiles, "myview.root/planes")
      sd.enable_ssh_cluster("worker[01-40]")
      sd.declare_histograms("planes", planes_hinit, planes_hfill)
      sd.fill_histograms(chunksize=10)
   """

   def __init__(self, inputfiles, savetoroot, reader=None):
      """
      Constructor required arguments:
       1. inputfiles = list of input files, as regular unix pathnames or urls
                       of the form root://path/to/file, readable on the hosts
                       where the histograms are filled
       2. savetoroot = path to a locally writable ROOT file where user histograms
                       are cached after filling; if more than one sshdask or
                       hddmview object shares the same file then append a
                       directory to the filename, as in savetoroot="myview.root/view_1"
      Constructor optional arguments:
       3. reader     = function reader(chunk) that yields the records to be passed
                       to the fill functions from a list of input files (one chunk,
                       see fill_histograms); hddm_reader("hddm_s") reads hddm files.
                       If None, the fill functions are called once per chunk with
                       the list of files in the chunk as the record.
      """
      self.inputfiles = list(inputfiles)
      self.reader = reader
      self.memorydir = ROOT.TDirectory(savetoroot.replace('/', '.') + "_resident",
                                       "histograms cached in memory")
      rootpath = savetoroot.split('/')
      isfile = 1
      while isfile < len(rootpath) and os.path.isdir('/'.join(rootpath[:isfile]) or '/'):
         isfile += 1
      self.savetorootfile = '/'.join(rootpath[:isfile])
      self.savetorootdir = '/'.join(rootpath[isfile:])
      if os.path.isfile(self.savetorootfile):
         f = ROOT.TFile(self.savetorootfile, "update")
         if self.savetorootdir and not f.GetDirectory(self.savetorootdir):
            f.mkdir(self.savetorootdir)
      else:
         f = ROOT.TFile(self.savetorootfile, "recreate")
         if self.savetorootdir:
            f.mkdir(self.savetorootdir)
      f.Close()
      self.histodefs = {}
      self.cluster_config = None
      self.canvases = {}
      self.current_canvas = None
      self.drawn_histos = {}
      self.events = []
      self.t_submit = 0

   def declare_histograms(self, setname, initfunc, fillfunc):
      """
      Declares a list of user-defined histograms to sshdask, with arguments:
       1. setname =  user-defined unique name for this set of histograms
       2. initfunc = user-defined function that creates an empty instance of
                     these histograms with title and axis labels assigned, and
                     returns them as a dict {name: histogram}
       3. fillfunc = user-defined function fillfunc(record, histos) that fills
                     the histograms in the dict histos from one record (see the
                     reader argument of the constructor)
      Both functions run on the cluster hosts, so they must import any modules
      they use themselves. Return value is the count of histograms declared.
      """
      nhistos = 0
      for hname,histo in _new_histos(initfunc).items():
         if hname != histo.GetName():
            print("sshdask.declare_histograms error -",
                  "histogram", hname, "does not match the ROOT object name",
                  histo.GetName() + ", please fix this and try again.")
            return nhistos
         nhistos += 1
      self.histodefs[setname] = {'init': initfunc, 'fill': fillfunc, 'filled': {}}
      return nhistos

   def list_histograms(self, cached=False):
      """
      Outputs a list of currently declared histograms managed by this object,
      with their entries if filled, or of the histograms in the cache file if
      cached=True; returns the count of histograms found.
      """
      nhistos = 0
      if not cached:
         for hset,histodef in self.histodefs.items():
            for hname,histo in _new_histos(histodef['init']).items():
               print("{0:15s}".format(histo.GetName()), end="")
               print(" {0:60s}".format(histo.GetTitle()), end="")
               h = self.get(hname, declared=False)
               if h:
                  print(" {0}".format(h.GetEntries()))
                  nhistos += 1
               else:
                  print(" {0}".format(" unfilled"))
      else:
         with ROOT.TFile(self.savetorootfile) as fsaved:
            if self.savetorootdir:
               ROOT.gDirectory.cd(self.savetorootdir)
            for key in ROOT.gDirectory.GetListOfKeys():
               histo = key.ReadObj()
               if isinstance(histo, ROOT.TH1):
                  print("{0:15s}".format(histo.GetName() + f";{key.GetCycle()}"), end="")
                  print(" {0:45s}".format(histo.GetTitle()), end="")
                  print(" {0:10.0f}".format(histo.GetEntries()), end="")
                  print("   {0}".format(key.GetDatime().AsString()))
                  nhistos += 1
      return nhistos

   def enable_ssh_cluster(self, hosts, workers_per_host=16, nat_hosts=None, nat_ports=(40100, 40200),
                          remote_python="env -u PYTHONPATH /usr/bin/python3", remote_env=None,
                          known_hosts="/etc/ssh/ssh_known_hosts", connect_timeout=20,
                          logfile=".sshdask.log", allowed_failures=6, start_spread=5, merge_fanin=8,
                          keep_alive=False):
      """
      Enable parallel filling of histograms on a dask cluster that is started by
      ssh for each fill_histograms call, and stopped when it ends. No return value.
       1. hosts - host names, as a list or as a string in the syntax of clush,
                  e.g. "worker[01-40],gpu[1-3,5]"; hosts that do not answer ssh
                  when the cluster starts are left out
       2. workers_per_host - single-threaded worker processes started on every host
       3. nat_hosts - {host: public_ip} for hosts behind NAT, which receive the
                  traffic for their public address with the destination rewritten
                  to another address of theirs; their workers listen on all
                  addresses and advertise public_ip, which takes a port fixed before
                  the worker starts: the workers get the first free ports from
                  nat_ports[0] up, their nannies from nat_ports[1] up (100 each), so
                  that several clusters can share a host.
                  (Their nannies still advertise the host's own address, so restarts
                  requested through the scheduler do not reach them; a nanny restarts
                  a crashed worker by itself.)
       4. remote_python - command that runs python on the hosts
       5. remote_env - {name: value} environment variables for the workers, e.g. the
                  xrootd client timeouts {"XRD_REQUESTTIMEOUT": 120}
       6. known_hosts - ssh known_hosts file used to check the host keys
       7. connect_timeout - seconds to wait for a host to answer ssh
       8. logfile - file that receives the workers' log output (dask's ssh launcher
                  stops reading it once they have started, which would leave them
                  blocked on a full channel)
       9. allowed_failures - worker deaths a task may cause before it counts as failed
      10. start_spread - seconds over which the first task of each worker is delayed
                  at random, so that hundreds of workers do not hit a file server in
                  the same instant
      11. merge_fanin - task results summed per merge task on the cluster
      12. keep_alive - keep the cluster running after fill_histograms, for the next
                  fill of any sshdask object with the same cluster settings, until
                  stop_ssh_clusters() is called or the kernel exits
      """
      env = " ".join(f"{k}={v}" for k, v in (remote_env or {}).items())
      self.cluster_config = dict(hosts=nodeset(hosts), workers_per_host=workers_per_host,
                                 nat_hosts=dict(nat_hosts or {}), nat_ports=nat_ports,
                                 remote_python=f"env {env} {remote_python}" if env else remote_python,
                                 connect_options={"known_hosts": known_hosts,
                                                  "connect_timeout": connect_timeout,
                                                  "keepalive_interval": 15, "keepalive_count_max": 3},
                                 logfile=logfile, allowed_failures=allowed_failures,
                                 start_spread=start_spread, merge_fanin=merge_fanin,
                                 keep_alive=keep_alive)

   def fill_histograms(self, chunksize=1, retries=2, **kwargs):
      """
      Scan over the full list of input files and fill all histograms that need
      filling if any, otherwise return immediately. Return value is the number
      of histograms that were updated.
       * chunksize - (int) number of input files processed by one task
       * retries - (int) times a failed task is resubmitted before
                   fill_histograms stops with an error naming its files
       * kwargs - any number of user-defined keyword arguments to be passed
                   to the user fill functions, as fillfunc(record, histos, **kwargs)
      """
      tofill = {}
      for hset,histodef in self.histodefs.items():
         histodef['filled'] = {}
         names = list(_new_histos(histodef['init']).keys())
         found = {h: self.get(h, declared=False) for h in names}
         if all(found.values()):
            histodef['filled'] = found
         else:
            tofill[hset] = histodef
      ntofill = sum(len(_new_histos(hd['init'])) for hd in tofill.values())
      if ntofill == 0:
         return 0
      chunks = [self.inputfiles[i:i+chunksize] for i in range(0, len(self.inputfiles), chunksize)]
      task = _fill_task({hset: (hd['init'], hd['fill']) for hset,hd in tofill.items()},
                       self.reader, kwargs)
      t0 = time.time()
      if self.cluster_config is None:
         print("found", ntofill, "histograms that need filling,",
               "doing that now in sequential mode...", flush=True)
         total = {}
         for chunk in chunks:
            total = merge_histos(total, task(chunk))
      else:
         print("found", ntofill, "histograms that need filling,",
               f"doing that now on {len(chunks)} tasks of {chunksize} files...", flush=True)
         total = self.run_on_cluster(task, chunks, private=getattr(self.reader, "private_cluster", False))
      with ROOT.TFile.Open(self.savetorootfile, "update") as fsaved:
         if self.savetorootdir:
            ROOT.gDirectory.cd(self.savetorootdir)
         for hset,histodef in tofill.items():
            for hname in _new_histos(histodef['init']):
               h = total[hname]
               h.Write()
               h.SetDirectory(self.memorydir)
               histodef['filled'][hname] = h
      print(f"fill_histograms filled {ntofill} histograms from {len(self.inputfiles)} input files",
            f"in {time.time() - t0:.0f} s", flush=True)
      return ntofill

   def run_on_cluster(self, task, args, label="tasks", retries=2, private=False):
      """
      Starts the ssh cluster, runs task(arg) for every arg in args, one task
      each, sums the dicts of histograms they return on the cluster
      (merge_fanin at a time), stops the cluster and returns the sum. Used by
      fill_histograms; available for other computations of the same kind.
      With private=True the computation gets a cluster of its own, even with
      keep_alive, which is stopped when it ends (used for hddm_reader, whose
      module must not share a process with ROOT's xrootd client). A computation
      that fails or is interrupted stops its cluster, also with keep_alive.
      """
      cfg = self.cluster_config
      t0 = time.time()
      key = json.dumps({k: v for k, v in cfg.items() if k not in ("keep_alive", "start_spread", "merge_fanin")},
                       sort_keys=True)
      if key in _running_clusters and not private:
         cluster, client = _running_clusters[key]
      else:
         cluster, client = _start_ssh_cluster(cfg)
         if cfg['keep_alive'] and not private:
            _running_clusters[key] = (cluster, client)
      failed = True
      try:
         t1 = self.t_submit = time.time()
         if t1 - t0 > 1:
            print(f"sshdask: {len(client.scheduler_info()['workers'])} workers up in {t1 - t0:.0f} s", flush=True)
         timed = _timed_task(task, cfg['start_spread'])
         merge = _merge_task()
         # hand the tasks to the hosts in turn, so that every host gets the same share even when there are
         # fewer tasks than workers; the preference is loose, so idle workers elsewhere can still take them
         hosts = sorted({w['host'] for w in client.scheduler_info()['workers'].values()})
         leaves = [client.submit(timed, a, workers=[hosts[k % len(hosts)]], allow_other_workers=True,
                                 retries=retries, pure=False)
                   for k, a in enumerate(args)]
         leafargs = {f.key: a for f, a in zip(leaves, args)}
         done = 0
         batch = []
         merging = as_completed(leaves)
         for future in merging:
            if future.status == "error":
               raise RuntimeError(f"sshdask: task {str(leafargs.get(future.key, 'merge'))[:200]} "
                                  f"failed: {future.exception()!r}")
            if future.key in leafargs:
               done += 1
               if done % max(1, len(args) // 10) == 0:
                  print(f"sshdask: {done} of {len(args)} {label} done, {time.time() - t1:.0f} s", flush=True)
            batch.append(future)
            if len(batch) >= cfg['merge_fanin'] or (merging.count() == 0 and len(batch) > 1):
               merging.add(client.submit(merge, *batch, pure=False))
               batch = []
         del leaves
         total = batch[0].result() if batch else {}
         self.events = [msg for _, msg in client.get_events("sshdask_task") if msg["start"] >= t1 - 1]
         failed = False
         return total
      finally:
         # a failed or interrupted fill (KeyboardInterrupt) leaves tasks running on the workers:
         # stop its cluster, also with keep_alive, so that nothing is left running on the hosts
         if failed and _running_clusters.get(key) == (cluster, client):
            del _running_clusters[key]
         if private or failed or key not in _running_clusters:
            _stop(cluster, client)

   def timing_summary(self, nslowest=5):
      """
      Prints the task timing of the last fill on the cluster: task times, the
      slowest tasks, failed attempts, and the tasks and mean time per host.
      """
      ok = [t for t in self.events if t["error"] is None]
      bad = [t for t in self.events if t["error"] is not None]
      if not ok:
         print("sshdask: no task timing recorded")
         return
      dts = sorted(t["dt"] for t in ok)
      last = max(t["start"] + t["dt"] for t in self.events)
      print(f"sshdask tasks: {len(ok)} succeeded, {len(bad)} failed attempts; per task min {dts[0]:.1f} s, "
            f"median {dts[len(dts) // 2]:.1f} s, max {dts[-1]:.1f} s; last end {last - self.t_submit:.1f} s "
            "after submission")
      for t in sorted(ok, key=lambda t: -t["dt"])[:nslowest]:
         print(f"  slowest: {t['arg']:30s} {t['host']:10s} {t['dt']:6.1f} s, started {t['start'] - self.t_submit:6.1f} s")
      for t in bad:
         print(f"  failed:  {t['arg']:30s} {t['host']:10s} after {t['dt']:6.1f} s: {t['error']}")
      hosts = {}
      for t in ok:
         hosts.setdefault(t["host"], []).append(t["dt"])
      print("  tasks per host (mean s): " + ", ".join(f"{h} {len(v)} ({sum(v) / len(v):.1f})"
                                                    for h, v in sorted(hosts.items())))

   def setup_canvas(self, prefix="canvas", width=500, height=400):
      """
      Create a new ROOT canvas for plotting in the output window
      of a cell in a jupyter notebook, returns the name.
      """
      cname = f"canvas{id(self)}"
      for i in range(999):
          if cname + f".{i}" in self.canvases:
              continue
          cname += f".{i}"
          break
      self.canvases[cname] = ROOT.TCanvas(cname, "", width, height)
      self.current_canvas = self.canvases[cname]
      return cname

   def update_canvas(self, cname=None):
      """
      Loop through the list of canvases with active plots in them
      and issue an update to refresh the display in jupyterhub.
      """
      if cname:
         self.canvases[cname].cd(0)
         self.canvases[cname].Update()
         IPython.display.display(self.canvases[cname])
      else:
         for canv in self.canvases.values():
            canv.cd(0)
            canv.Update()
            IPython.display.display(canv)

   def draw(self, histos, options="", width=500, height=400,
            titles=1, stats=1, fits=0):
      """
      Emulates the TH1.Draw() method for an array of histograms.
       1) histos - name of histogram to draw, or multidimensional array
                   of the names of histograms to be drawn;
          [..] if histos is a one-dimensional list then the histograms
                   identified in the list are drawn in equal-size divisions
                   across a single row, with each plot occupying width x
                   height in the drawing area of the canvas;
          [[..]..] if histos is a two-dimensional list then the histograms
                   are drawn on a rectangular grid of equal-size boxes,
                   each of dimension width x height;
          [[[..]..]..] if histos is a three-dimensional list then it is
                   treated like a two-dimensional array, with the histograms
                   listed in the third dimension all drawn on the same plot;
       2) options - a string or array of strings with the same shape as
                   histos, that is passed to TH1.Draw in the option argument;
       3) width - optional argument giving the pixel width of each plot;
       4) height - optional argument giving the pixel height of each plot;
       5) titles - 1/0 for whether to display histogram titles or not;
       6) stats - 1/0 for whether to display statistics boxes or not
                   (or a string such as "ien", passed to TStyle::SetOptStat);
       7) fits - 1/0 for whether to display fit parameter boxes or not;
      Return value is the total number of histograms plotted.
      (Same as hddmview.draw.)
      """
      ROOT.gStyle.SetOptTitle(titles)
      ROOT.gStyle.SetOptStat(stats)
      ROOT.gStyle.SetOptFit(fits)
      if not isinstance(histos, list):
         grid, opts = [[[histos]]], [[[options]]]
      elif len(histos) > 0 and not isinstance(histos[0], list):
         grid = [[[h] for h in histos]]
         opts = [[[o] for o in options]] if isinstance(options, list) else options
      else:
         grid = [[h if isinstance(h, list) else [h] for h in row] for row in histos]
         if isinstance(options, list):
            opts = [[o if isinstance(o, list) else [o] for o in row] for row in options]
         else:
            opts = options
      ny = len(grid)
      nx = max(len(row) for row in grid)
      self.setup_canvas(width=width*nx, height=height*ny)
      if nx * ny > 1:
         self.current_canvas.Divide(nx, ny)
      nhistos = 0
      for iy, row in enumerate(grid):
         for ix, pad in enumerate(row):
            self.current_canvas.cd(iy * nx + ix + 1 if nx * ny > 1 else 0)
            for i, hname in enumerate(pad):
               histo = self.get(hname)
               if not histo:
                  continue
               try:
                  opt = opts[iy][ix][min(i, len(opts[iy][ix]) - 1)] if isinstance(opts, list) else opts
               except (IndexError, TypeError):
                  raise ValueError("arguments histos and options must have the same shape " +
                                   "if either one of them is an array or a list")
               histo.Draw(opt if i == 0 else opt + " same")
               nhistos += 1
               self.drawn_histos[histo.GetName()] = histo
      self.current_canvas.cd(0)
      self.current_canvas.Draw()
      return nhistos

   def get(self, hname, declared=True):
      """
      Look for histogram named hname in the cache and return if found,
      otherwise look for an empty histogram in the defined histodefs
      with this name and return the empty copy (unless declared=False),
      else return None.
      """
      for histodef in self.histodefs.values():
         if hname in histodef['filled']:
            return histodef['filled'][hname]
      with ROOT.TFile(self.savetorootfile) as fsaved:
         if self.savetorootdir:
            ROOT.gDirectory.cd(self.savetorootdir)
         h = ROOT.gDirectory.Get(hname)
         if h:
            h.SetDirectory(self.memorydir)
            return h
      if not declared:
         return None
      for histodef in self.histodefs.values():
         for histo in _new_histos(histodef['init']).values():
            if hname == histo.GetName():
               histo.SetDirectory(self.memorydir)
               return histo
      return None

   def put(self, hist):
      """
      Save histogram hist in the cache root directory, and
      return True for success, False for failure.
      """
      with ROOT.TFile(self.savetorootfile, "update") as fsaved:
         if self.savetorootdir:
            ROOT.gDirectory.cd(self.savetorootdir)
         try:
            hist.Write()
         except:
            return False
      return True

   def dump_histodefs(self):
      """
      Scans through the histodefs dictionary and lists all of the objects
      that are registered within the data structure. If any are TH1 objects
      then they are checked that they have not been deleted at some point
      leaving an invalid reference behind.
      """
      print("declared histodefs:")
      for hset,histodef in self.histodefs.items():
         print(f"  {hset}:")
         for keyword in histodef:
            if keyword == 'filled':
               print(f"      '{keyword}':")
               for hname,histo in histodef[keyword].items():
                  print(f"        {hname}:", end=' ')
                  try:
                     print(histo.GetName(), histo.GetTitle(), end=' ')
                     print(histo.GetEntries())
                  except:
                     print("*** invalid reference to TH1 object ***")
            else:
               print(f"      '{keyword}':", histodef[keyword])


def _new_histos(initfunc):
   """
   Calls the user initfunc with ROOT's automatic adding of new histograms to the
   current directory switched off, and returns its dict of histograms.
   """
   status = ROOT.TH1.AddDirectoryStatus()
   ROOT.TH1.AddDirectory(False)
   try:
      return initfunc()
   finally:
      ROOT.TH1.AddDirectory(status)


def stop_ssh_clusters():
   """
   Stops the clusters kept running by enable_ssh_cluster(keep_alive=True).
   """
   while _running_clusters:
      _stop(*_running_clusters.popitem()[1])

atexit.register(stop_ssh_clusters)


def _stop(cluster, client):
   client.close()
   cluster.close()
   cluster.sshdask_log.close()


def hddm_reader(hddmclass="hddm_s"):
   """
   Returns a reader for the sshdask constructor that yields the records of the
   hddm files in a chunk, read with gluex.<hddmclass>.istream. The hddm module is
   imported only where the reader runs: its wheel carries its own copy of the
   XRootD client library, and once it is imported, ROOT's next root:// open in the
   same process can crash (seen with ROOT 6.40), so keep it out of the notebook
   kernel by enabling the ssh cluster. For the same reason a fill with this reader
   always runs on a cluster of its own, which is not kept alive for other fills.
   """
   def reader(chunk):
      import importlib
      hddm = importlib.import_module(f"gluex.{hddmclass}")
      for infile in chunk:
         for rec in hddm.istream(infile):
            yield rec
   reader.private_cluster = True
   return reader


def nodeset(hosts):
   """
   Expands a host list in the syntax of clush into a list of host names, e.g.
   "worker[01-03,7],gpu1" -> ["worker01", "worker02", "worker03", "worker07", "gpu1"]
   (ranges keep the zero padding of their first number). A list is returned as is.
   """
   if not isinstance(hosts, str):
      return list(hosts)
   items, depth, cur = [], 0, ""
   for c in hosts.replace(" ", ""):
      depth += (c == "[") - (c == "]")
      if c == "," and depth == 0:
         items.append(cur)
         cur = ""
      else:
         cur += c
   if cur:
      items.append(cur)
   out = []
   for item in items:
      m = re.match(r"^(.*?)\[([^\]]*)\](.*)$", item)
      if not m:
         out.append(item)
         continue
      prefix, ranges, rest = m.groups()
      for r in ranges.split(","):
         lo, _, hi = r.partition("-")
         width = len(lo) if lo.startswith("0") else 0
         for n in range(int(lo), int(hi or lo) + 1):
            out += nodeset(f"{prefix}{n:0{width}d}{rest}")
   return out


def _fill_task(histosets, reader, kwargs):
   """
   Returns the function run by one task: it creates the histograms of every
   set in histosets {setname: (initfunc, fillfunc)}, fills them from the records
   of its chunk of input files, and returns them all as one dict {name: histogram}.
   """
   def task(chunk):
      import ROOT
      _root_in_worker(ROOT)
      ROOT.TH1.AddDirectory(False)
      sets = [(initfunc(), fillfunc) for initfunc, fillfunc in histosets.values()]
      records = reader(chunk) if reader else [chunk]
      for record in records:
         for histos, fillfunc in sets:
            fillfunc(record, histos, **kwargs)
      out = {}
      for histos, fillfunc in sets:
         for name, h in histos.items():
            h.SetDirectory(0)
            out[name] = h
      return out
   return task


def merge_histos(*parts):
   """
   Sum of several dicts of ROOT histograms {name: histogram}; a histogram
   missing from some of them counts as empty.
   """
   total = dict(parts[0])
   for h in parts[1:]:
      for name, hh in h.items():
         if name in total:
            total[name].Add(hh)
         else:
            total[name] = hh
   return total


def _merge_task():
   """
   Returns merge_histos as a closure: dask sends module-level functions by
   reference, which the workers could not import, and closures by value.
   """
   def merge(*parts):
      import ROOT
      _root_in_worker(ROOT)
      return merge_histos(*parts)
   return merge


def _root_in_worker(ROOT):
   """
   Prepares ROOT in a worker process:
    - enables ROOT's thread safety: a worker runs its task in one thread while
      other threads of the process deserialize and serialize the histograms it
      receives and returns through ROOT; without the lock, ROOT's interpreter is
      corrupted by the concurrent use, and the workers crash or report garbled
      C++ headers;
    - restores the default signal handling: a crashing worker then dies at once,
      so that its nanny restarts it and dask resubmits its task, instead of
      hanging in ROOT's crash handler while it runs gdb for a stack trace.
   Called by the worker plugin when a worker starts, and again by every task.
   """
   ROOT.EnableThreadSafety()
   ROOT.gSystem.ResetSignals()


class _ROOTWorkerSetup(WorkerPlugin):
   """
   Worker plugin that calls _root_in_worker in every worker of the cluster when it
   starts, before it receives any ROOT object, including workers restarted later.
   """
   name = "sshdask-root"

   def setup(self, worker):
      import ROOT
      _root_in_worker(ROOT)
      worker.sshdask_root_ready = True


def _timed_task(func, start_spread, retry_delay=10):
   """
   Wraps func for run_on_cluster: delays the first task on each worker by a
   random 0 ... start_spread s and logs every attempt (argument, host, start,
   duration, error) as a dask event "sshdask_task" for timing_summary. A failed
   attempt waits retry_delay s before it reports the error, so that the retries
   of a task that hit a brief outage (a file server not answering) are spread out.
   """
   def task(arg):
      from distributed import get_worker
      worker = get_worker()
      if start_spread and not getattr(worker, "sshdask_started", False):
         worker.sshdask_started = True
         time.sleep(random.uniform(0, start_spread))
      t0 = time.time()
      entry = {"arg": _arg_label(arg), "host": socket.gethostname().split(".")[0], "start": t0}
      try:
         result = func(arg)
      except Exception as e:
         worker.log_event("sshdask_task", dict(entry, dt=time.time() - t0, error=repr(e)[:200]))
         time.sleep(retry_delay)
         raise
      worker.log_event("sshdask_task", dict(entry, dt=time.time() - t0, error=None))
      return result
   return task


def _arg_label(arg):
   """
   Short name of a task argument for the timing summary: the file name of a
   path or url, or the first and last file names of a chunk.
   """
   if isinstance(arg, str):
      return arg.split("/")[-1]
   if isinstance(arg, list) and arg:
      return _arg_label(arg[0]) + (f" ... {_arg_label(arg[-1])}" if len(arg) > 1 else "")
   s = str(arg)
   return s if len(s) <= 30 else s[:27] + "..."


def _start_ssh_cluster(cfg):
   """
   Starts the dask scheduler in this process and the workers by ssh on every host
   of cfg['hosts'] that answers, as configured by sshdask.enable_ssh_cluster.
   Returns (cluster, client) once all workers have registered.
   """
   # dask's ssh launcher logs every start-up line of every worker, flooding the notebook
   for logname in ("distributed", "asyncssh"):
      logging.getLogger(logname).setLevel(logging.WARNING)
   # the scheduler holds two connections per worker (worker and nanny), beyond the usual
   # soft limit of 1024 open files for a few hundred workers
   soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
   resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
   dask.config.set({"distributed.scheduler.allowed-failures": cfg['allowed_failures'],
                    "distributed.admin.low-level-log-length": 1000000})
   with ThreadPoolExecutor(max(1, len(cfg['hosts']))) as ex:
      up = dict(zip(cfg['hosts'], ex.map(_host_answers, cfg['hosts'])))
   hosts = [h for h in cfg['hosts'] if up[h]]
   down = [h for h in cfg['hosts'] if not up[h]]
   if down:
      print(f"sshdask: not answering ssh, left out: {', '.join(down)}")
   workers = {}
   for h in hosts:
      kwargs = {"n_workers": cfg['workers_per_host'], "nthreads": 1}
      if h in cfg['nat_hosts']:
         workers[h] = {"cls": _NATSSHWorker,
                       "options": {"address": h, "connect_options": cfg['connect_options'],
                                   "remote_python": cfg['remote_python'], "kwargs": kwargs,
                                   "public_ip": cfg['nat_hosts'][h], "ports": cfg['nat_ports']}}
      else:
         workers[h] = {"cls": SSHWorker,
                       "options": {"address": h, "connect_options": cfg['connect_options'],
                                   "remote_python": cfg['remote_python'],
                                   "worker_class": "distributed.Nanny",
                                   "kwargs": dict(kwargs, host=socket.getfqdn(h))}}
   scheduler = {"cls": "distributed.Scheduler",
                "options": {"host": socket.getfqdn(), "port": 0, "dashboard_address": ":0"}}
   cluster = SpecCluster(workers, scheduler, name="sshdask")
   cluster.sshdask_log = _drain_ssh_output(cluster, cfg['logfile'])
   client = Client(cluster)
   client.register_plugin(_ROOTWorkerSetup())
   client.wait_for_workers(len(hosts) * cfg['workers_per_host'], timeout=600)
   return cluster, client


def _host_answers(host, timeout=10):
   """
   True if host accepts an ssh login (made without delegating a Kerberos ticket,
   so that it adds nothing to the user's kernel keyring on the host).
   """
   try:
      r = subprocess.run(["ssh", "-o", "GSSAPIDelegateCredentials=no", "-o", "BatchMode=yes",
                          "-o", f"ConnectTimeout={timeout}", host, "true"],
                         capture_output=True, timeout=3 * timeout)
      return r.returncode == 0
   except subprocess.TimeoutExpired:
      return False


def _drain_ssh_output(cluster, logfile):
   """
   Keeps reading the output channels of the workers' ssh sessions and appends it
   to logfile. dask's ssh launcher reads them only until the workers have started
   and leaves them open; any later log output would fill the channel buffer and
   block the workers.
   """
   log = open(logfile, "a")
   log.write(f"==== {time.ctime()} sshdask cluster {cluster.scheduler_address}\n")
   async def drain(stream, label):
      while True:
         line = await stream.readline()
         if not line:
            break
         log.write(f"{label} {line.rstrip()}\n")
         log.flush()
   for name, w in cluster.workers.items():
      for stream in (w.proc.stdout, w.proc.stderr):
         asyncio.run_coroutine_threadsafe(drain(stream, name), cluster.loop.asyncio_loop)
   return log


class _NATSSHWorker(SSHWorker):
   """
   Starts n nanny-supervised dask workers on a host behind NAT over one ssh
   connection (sshd refuses many simultaneous logins). The nannies and workers
   listen on all addresses, at free ports from ports[1] and ports[0] up, and the
   workers advertise public_ip with their port. dask's own ssh worker gives every worker
   of a connection the same options, so this repeats its start() with options
   per worker.
   """
   def __init__(self, *args, public_ip=None, ports=(40100, 40200), **kwargs):
      super().__init__(*args, **kwargs)
      self.public_ip = public_ip
      self.ports = ports

   async def start(self):
      import asyncssh
      self.connection = await asyncssh.connect(self.address, **self.connect_options)
      worker_ports, nanny_ports = await self.free_ports()
      set_env = 'env DASK_INTERNAL_INHERIT_CONFIG="{}"'.format(dask.config.serialize(dask.config.global_config))
      spec = {i: {"cls": "distributed.Nanny",
                  "opts": dict(self.kwargs, host="0.0.0.0", port=nanny_ports[i],
                               worker_port=worker_ports[i],
                               contact_address=f"tcp://{self.public_ip}:{worker_ports[i]}")}
              for i in range(self.n_workers)}
      cmd = " ".join([set_env, self.remote_python, "-m", "distributed.cli.dask_spec", self.scheduler,
                      "--spec", "'%s'" % json.dumps(spec)])
      self.proc = await self.connection.create_process(cmd)
      started = 0
      while started < self.n_workers:
         line = await self.proc.stderr.readline()
         if not line.strip():
            raise Exception(f"sshdask: workers on {self.address} failed to start")
         if "worker at" in line:
            started += 1
      await ProcessInterface.start(self)

   async def free_ports(self, span=100):
      """
      The first n_workers ports from ports[0] up and from ports[1] up (span each)
      that nothing on the host listens on, found on the host itself.
      """
      probe = ("import socket\n"
               "def free(base):\n"
               "   out = []\n"
               f"   for p in range(base, base + {span}):\n"
               "      s = socket.socket()\n"
               "      try:\n"
               "         s.bind(('0.0.0.0', p))\n"
               "         out.append(p)\n"
               "      except OSError:\n"
               "         pass\n"
               "      s.close()\n"
               "   return out\n"
               f"print(free({self.ports[0]}))\n"
               f"print(free({self.ports[1]}))\n")
      r = await self.connection.run(f"{self.remote_python} -c {shlex.quote(probe)}")
      free = [json.loads(line) for line in r.stdout.split("\n")[:2]]
      if r.exit_status != 0 or min(len(f) for f in free) < self.n_workers:
         raise Exception(f"sshdask: fewer than {self.n_workers} free ports on {self.address} "
                         f"from {self.ports[0]} and {self.ports[1]} up: {r.stderr.strip()[:200]}")
      return free[0][:self.n_workers], free[1][:self.n_workers]
