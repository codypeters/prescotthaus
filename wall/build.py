"""Builds the public site, with the lock-screen wallpaper rendered from live station data.
Run by .github/workflows/wallpaper.yml. On a schedule it stops early unless the wallpaper would change.
Writes the finished site to _site/ and says whether to publish it (deploy=yes|no)."""
import hashlib, os, re, shutil, subprocess, sys, tempfile, time, urllib.request
ROOT=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE=os.environ.get("LIVE_URL","https://codypeters.github.io/prescotthaus")
EVENT=os.environ.get("EVENT","push"); OUT=os.environ.get("OUT",os.path.join(ROOT,"_site")); PORT=8799
CHROME=os.environ.get("CHROME") or shutil.which("google-chrome") or shutil.which("chromium") or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
W,H=1290,2796

def finish(deploy):
    print("deploy="+deploy)
    if os.environ.get("GITHUB_OUTPUT"): open(os.environ["GITHUB_OUTPUT"],"a").write("deploy="+deploy+"\n")
    sys.exit(0)
def live(path):
    try: return urllib.request.urlopen(f"{LIVE}/{path}?t={int(time.time())}",timeout=20).read()
    except Exception: return None
def chrome(*args,query=""):
    tmp=tempfile.mkdtemp(prefix="hauswall-")
    return subprocess.run([CHROME,"--headless=new","--no-sandbox","--disable-gpu","--hide-scrollbars","--force-device-scale-factor=1",
        f"--window-size={W},{H}",f"--user-data-dir={tmp}","--virtual-time-budget=20000",*args,f"http://127.0.0.1:{PORT}/wall/wall.html?once=1{query}"],
        capture_output=True,text=True,timeout=120).stdout
def jpeg_size(b):
    i=2
    while i<len(b)-9:
        if b[i]!=0xFF: return None
        m=b[i+1]; n=int.from_bytes(b[i+2:i+4],"big")
        if 0xC0<=m<=0xCF and m not in (0xC4,0xC8,0xCC): return int.from_bytes(b[i+7:i+9],"big"),int.from_bytes(b[i+5:i+7],"big")
        i+=2+n
    return None

srv=subprocess.Popen([sys.executable,"-m","http.server",str(PORT),"--bind","127.0.0.1","--directory",ROOT],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
try:
    time.sleep(1.5)
    dom=chrome("--dump-dom")
    ready=(re.search(r'data-ready="([^"]*)"',dom) or [None,""])[1]; page=(re.search(r'data-state="([^"]*)"',dom) or [None,""])[1]
    design=hashlib.sha1(open(os.path.join(ROOT,"wall","wall.html"),"rb").read()).hexdigest()[:8]
    state=f"{page}|{design}"; old=(live("wall/state.txt") or b"").decode().strip()
    print("page ready:",ready or "no","| state:",state,"| published:",old or "none")
    image=None; plain=None
    if ready=="yes" and page:
        if EVENT=="schedule" and state==old: finish("no")           # nothing new to show
        shot=os.path.join(tempfile.mkdtemp(prefix="hauswall-"),"wallpaper.jpg"); chrome(f"--screenshot={shot}")
        data=open(shot,"rb").read() if os.path.exists(shot) else b""
        if jpeg_size(data)==(W,H): image=data
        shot2=os.path.join(tempfile.mkdtemp(prefix="hauswall-"),"test.jpg"); chrome(f"--screenshot={shot2}",query=f"&plain={int(time.time())}")   # neutral test image
        data2=open(shot2,"rb").read() if os.path.exists(shot2) else b""
        if jpeg_size(data2)==(W,H): plain=data2
        else: print("render came out wrong:",jpeg_size(data))
    if image is None:                                                # station unreachable or render failed: never publish a broken image
        if EVENT=="schedule": finish("no")
        image=live("wallpaper.jpg"); state=old
        if not image or jpeg_size(image)!=(W,H): sys.exit("no wallpaper to publish")
    shutil.rmtree(OUT,ignore_errors=True)
    shutil.copytree(ROOT,OUT,ignore=shutil.ignore_patterns(".git",".github","_site","*.py","__pycache__",".DS_Store"))
    for rel in ("wallpaper.jpg",os.path.join("wall","wallpaper.jpg")): open(os.path.join(OUT,rel),"wb").write(image)
    plain=plain or live("test-wallpaper.jpg")
    if plain: open(os.path.join(OUT,"test-wallpaper.jpg"),"wb").write(plain)
    open(os.path.join(OUT,"wall","state.txt"),"w").write(state+"\n")
    print("built",OUT,"wallpaper bytes:",len(image)); finish("yes")
finally:
    srv.terminate()
