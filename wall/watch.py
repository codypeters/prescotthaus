"""Keeps the published wallpaper current without anyone touching it.
One run watches the station (a light check every 30 s). The moment the latest detection changes it renders,
the workflow publishes, and the run starts its own successor. A timer restarts the chain if it ever breaks.
At night it does one check and stops; the timer covers the night.
Outputs: deploy=yes|no (publish _site now), chain=yes|no (start the next watcher)."""
import json, math, os, subprocess, sys, time, urllib.request
from datetime import datetime, timedelta, timezone
HERE=os.path.dirname(os.path.abspath(__file__))
EVENT=os.environ.get("EVENT","push"); REPO=os.environ.get("REPO",""); RUN_ID=os.environ.get("RUN_ID","0")
LIVE=os.environ.get("LIVE_URL","https://codypeters.github.io/prescotthaus")
WATCH=int(os.environ.get("WATCH_SECONDS","1200")); POLL=30; FULL_EVERY=300

def out(**kv):
    for k,v in kv.items():
        print(f"{k}={v}")
        if os.environ.get("GITHUB_OUTPUT"): open(os.environ["GITHUB_OUTPUT"],"a").write(f"{k}={v}\n")
def daylight(margin=1.4):
    """True from a little before dawn to a little after dusk at the Haus (Arizona time, no daylight saving)."""
    t=datetime.now(timezone.utc)-timedelta(hours=7); doy=t.timetuple().tm_yday
    decl=math.radians(-23.44*math.cos(2*math.pi*(doy+10)/365)); lat=math.radians(34.54)
    half=math.acos(-math.tan(lat)*math.tan(decl))*12/math.pi; hour=t.hour+t.minute/60
    return 12.5-half-margin <= hour <= 12.5+half+margin
def latest_id():
    try:
        q=json.dumps({"query":'{station(id:"33206"){detections(first:1){nodes{id}}}}'}).encode()
        r=urllib.request.urlopen(urllib.request.Request("https://app.birdweather.com/graphql",q,{"Content-Type":"application/json"}),timeout=15)
        return json.load(r)["data"]["station"]["detections"]["nodes"][0]["id"]
    except Exception: return None
def published_id():
    try: return urllib.request.urlopen(f"{LIVE}/wall/state.txt?t={int(time.time())}",timeout=15).read().decode().split("|")[0].strip()
    except Exception: return None
def build(event):
    # A watcher runs for up to 20 minutes; pick up any page changes pushed since it started, so a deploy never puts an older page back.
    if os.environ.get("GITHUB_ACTIONS"):
        try: subprocess.run(["git","-C",os.path.dirname(HERE),"pull","--ff-only","--quiet","origin","main"],timeout=60,capture_output=True)
        except Exception: pass
    env={k:v for k,v in os.environ.items() if k!="GITHUB_OUTPUT"}; env["EVENT"]=event
    r=subprocess.run([sys.executable,os.path.join(HERE,"build.py")],env=env,capture_output=True,text=True,timeout=400)
    print(r.stdout.strip()); 
    if r.returncode: print(r.stderr.strip()[-600:])
    return r.returncode==0 and "deploy=yes" in r.stdout
def older_watcher():
    """Another watcher that started before this one: then this one is a spare and should stop."""
    try:
        r=subprocess.run(["gh","run","list","-R",REPO,"--workflow","wallpaper.yml","--status","in_progress","--json","databaseId,event"],capture_output=True,text=True,timeout=30)
        return any(x["event"]!="push" and int(x["databaseId"])<int(RUN_ID) for x in json.loads(r.stdout or "[]"))
    except Exception: return False

if EVENT=="push" or os.environ.get("FORCE")=="true":                                  # the site itself changed: publish once, leave the watching to the chain
    ok=build("push"); out(deploy="yes" if ok else "no",chain="no"); sys.exit(0 if ok else 1)
if EVENT=="schedule" and older_watcher():          # the chain is alive; this timer run has nothing to do
    print("a watcher is already running"); out(deploy="no",chain="no"); sys.exit(0)
if not daylight():                                 # night: one full check, no chain
    out(deploy="yes" if build("schedule") else "no",chain="no"); sys.exit(0)

start=time.time(); last_full=0; checked_spare=False; skipped=set(); pub=published_id()
while time.time()-start<WATCH:
    now=time.time(); cur=latest_id()
    changed=cur and pub and cur!=pub and cur not in skipped
    if changed or now-last_full>=FULL_EVERY:       # a new bird, or time for the full check that catches dusk and midnight
        if changed: time.sleep(4); skipped.add(cur)      # an unsure bird changes nothing on the wallpaper: look once, then move on
        last_full=now
        if build("schedule"): out(deploy="yes",chain="yes"); sys.exit(0)
        pub=published_id() or pub
    if not checked_spare and now-start>75:
        checked_spare=True
        if older_watcher(): print("an older watcher is running; stopping this one"); out(deploy="no",chain="no"); sys.exit(0)
    time.sleep(POLL)
out(deploy="no",chain="yes" if daylight() else "no")
