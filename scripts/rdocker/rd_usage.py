"""`rdocker usage [hours]`: the compute each pool machine really uses next to its job slots and what it has.

Now:     slots held / open, CPU busy, memory used, disk wait, jobs waiting: sampled over SAMPLE_S on the machine.
History: from the machine's runs.log: slot time held and the CPU time of the jobs, as a share of all there was.
         A job's CPU time leaves out its database container, so history reads a little low for db jobs.
The verdict names what holds a machine back (verdict()). Read-only. Per-minute history of CPU, memory and running
jobs lives on the dashboard; docs: commands/docker.md."""
import concurrent.futures
import json
import subprocess

import rd_fleet

SAMPLE_S = 4
LOG_TAIL = 6000000
REMOTE = r'''
import calendar,json,os,re,subprocess,sys,time
S,HOURS,SLOTS,TAIL=int(sys.argv[1]),json.loads(sys.argv[2]),int(sys.argv[3]),int(sys.argv[4])
R=os.path.expanduser("~/rr"); o={}; mac=sys.platform=="darwin"
def sh(*a): return subprocess.run(a,capture_output=True,text=True,timeout=30).stdout
if mac:
    us,sy,idle=map(int,sh("/usr/sbin/iostat","-n","0","-c","2","-w",str(S)).strip().splitlines()[-1].split()[:3])
    o.update(cpu=100-idle,iowait=0,cores=os.cpu_count(),mem=100-int(sh("/usr/sbin/sysctl","-n","kern.memorystatus_level")))
else:
    def st(): return [int(x) for x in open("/proc/stat").readline().split()[1:9]]
    a=st(); time.sleep(S); d=[y-x for x,y in zip(a,st())]; t=sum(d) or 1
    m=dict(re.findall(r"^(\w+):\s*(\d+)",open("/proc/meminfo").read(),re.M))
    o.update(cpu=round(100*(t-d[3]-d[4])/t),iowait=round(100*d[4]/t),cores=os.cpu_count(),
             mem=round(100-100*int(m["MemAvailable"])/int(m["MemTotal"])))
import fcntl
def held(p):
    try: f=open(p)
    except OSError: return False
    try: fcntl.flock(f,fcntl.LOCK_SH|fcntl.LOCK_NB); return False
    except OSError: return True
    finally: f.close()
o["busy"]=sum(held("%s/slots/%d"%(R,i)) for i in range(SLOTS))
try: o["cap"]=min(SLOTS,int(open(R+"/slots.cap").read()))
except (OSError,ValueError): o["cap"]=SLOTS
try: o["waiting"]=sum(1 for f in os.listdir(R+"/wait") if f.isdigit())
except OSError: o["waiting"]=0
now=time.time(); rows=[]
for p in (R+"/log/runs.log",):
    try:
        with open(p,"rb") as f:
            f.seek(max(0,os.path.getsize(p)-TAIL)); text=f.read().decode("utf-8","replace")
    except OSError: continue
    for l in text.splitlines():
        try: end=calendar.timegm(time.strptime(l[:19],"%Y-%m-%dT%H:%M:%S"))-(-1 if l[19]=="-" else 1)*(int(l[20:22])*3600+int(l[22:24])*60)
        except (ValueError,IndexError): continue
        g=lambda k:float((re.search(r"\b%s=(\d+(?:\.\d+)?)"%k,l) or [0,0])[1])
        rows.append((end,g("prepare_s"),g("cmd_s"),g("cpu_s"),g("wait_s")))
o["hist"]={}
for h in HOURS:
    lo=now-h*3600; slot=cpu=setup=wait=n=0
    for end,p,c,u,w in rows:
        if end<lo: continue
        d=p+c; k=min(1,(end-lo)/d) if d else 1
        n+=1; slot+=d*k; cpu+=u*k; setup+=p*k; wait+=w
    o["hist"][h]=dict(jobs=n,slot_s=slot,cpu_s=cpu,setup_s=setup,wait_s=wait)
    o["log_from"]=rows[0][0] if rows else now
print(json.dumps(o))
'''


def verdict(r):
    """What holds the machine back now, from one reading."""
    if not r["cap"]:
        return "not taking jobs (sharing is off or it is drained)"
    full = (r["busy"] >= r["cap"] or (r["waiting"] > 0 and r["busy"] >= 0.8 * r["cap"]))
    if r["cpu"] >= 85:
        return "FULL: processor is the limit"
    if r["iowait"] >= 20:
        return "DISK: jobs wait on the disk"
    if r["mem"] >= 80:
        return "MEMORY: little left"
    if full and r["cpu"] < 65:
        return "JOB LIMIT: slots full, processor has room"
    if full:
        return "busy, near its limit"
    return "idle" if not r["busy"] else "has room for more jobs"


def shares(r, hours):
    """-> (slot %, job CPU %, set-up % of slot time, average wait s) of the last `hours`, None with no jobs."""
    h = r["hist"][str(hours)]
    if not h["jobs"] or not r["cap"]:
        return None
    t = hours * 3600.0
    return (100 * h["slot_s"] / (t * r["cap"]), 100 * h["cpu_s"] / (t * r["cores"]),
            100 * h["setup_s"] / h["slot_s"] if h["slot_s"] else 0.0, h["wait_s"] / h["jobs"])


def read(m, hours):
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ControlPath=none", m["alias"],
           "python3 - %d '%s' %d %d" % (SAMPLE_S, json.dumps(hours), m["max_slots"], LOG_TAIL)]
    try:
        p = subprocess.run(cmd, input=REMOTE, capture_output=True, text=True, timeout=45)
        return json.loads(p.stdout)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return None


def table(rows, hours):
    out = ["NOW         jobs    processor  memory  disk wait  waiting  what holds it back"]
    for name, r in rows:
        out.append("%-10s %s" % (name, "not answering" if r is None else "%2d/%-2d   %4d%%      %3d%%    %3d%%       %3d      %s" % (
            r["busy"], r["cap"], r["cpu"], r["mem"], r["iowait"], r["waiting"], verdict(r))))
    for h in hours:
        out += ["", "LAST %d H    jobs   slots held  processor used by jobs  set-up share  average wait" % h]
        for name, r in rows:
            s = shares(r, h) if r else None
            if s:
                out.append("%-10s %5d    %4.0f%%       %4.0f%%                  %3.0f%%         %4.0fs" % (
                    (name, r["hist"][str(h)]["jobs"]) + s))
    return "\n".join(out)


def main(argv):
    hours = [int(a) for a in argv if a.isdigit() and 1 <= int(a) <= 72] or [3, 24]
    if len(argv) != len([a for a in argv if a.isdigit() and 1 <= int(a) <= 72]):
        print("usage: rdocker usage [hours 1-72] ...")
        return 2
    ms = [m for m in rd_fleet.workers(rd_fleet.load()) if m.get("enabled")]
    with concurrent.futures.ThreadPoolExecutor(len(ms)) as ex:
        rows = list(zip([m["name"] for m in ms], ex.map(lambda m: read(m, hours), ms)))
    print(table(rows, hours))
    return 0
