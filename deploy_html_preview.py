#!/usr/bin/env python3
import argparse, html, json, mimetypes, os, pathlib, posixpath, re, ssl, sys, tempfile, urllib.error, urllib.parse, urllib.request, uuid, zipfile
from html.parser import HTMLParser

DEFAULT_UPLOAD_URL = os.environ.get("HTML_PREVIEW_UPLOAD_URL", "https://dms-qw-uat.longfor.com/preview-upload")
DEFAULT_VERIFY_TLS = os.environ.get("HTML_PREVIEW_VERIFY_TLS", "0")
URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
IMPORT_RE = re.compile(r"@import\s+(?:url\(\s*)?['\"]?([^'\"\)\s;]+)", re.IGNORECASE)

def truthy(v): return str(v or "").strip().lower() not in {"0","false","no","off",""}

def is_external_or_ignored(raw_url):
    value = html.unescape((raw_url or "").strip())
    if not value or value.startswith("#"): return True
    if value.startswith("//"): return True
    if urllib.parse.urlsplit(value).scheme: return True
    return False

def url_path(raw_url):
    value = html.unescape((raw_url or "").strip()).strip("\"'")
    path = urllib.parse.unquote(urllib.parse.urlsplit(value).path)
    if not path: return None
    if path.startswith("/"): raise ValueError("root-relative not supported: %s" % raw_url)
    return path

def css_refs(css_text):
    refs = []
    for m in URL_RE.finditer(css_text or ""): refs.append(m.group(2).strip())
    for m in IMPORT_RE.finditer(css_text or ""): refs.append(m.group(1).strip())
    return refs

class HTMLResourceParser(HTMLParser):
    ATTRS = {"a":("href",),"audio":("src",),"embed":("src",),"iframe":("src",),"img":("src",),
             "input":("src",),"link":("href",),"object":("data",),"script":("src",),
             "source":("src",),"track":("src",),"video":("src","poster")}
    def __init__(self):
        HTMLParser.__init__(self); self.refs=[]; self.inline_css=[]; self.in_style=False
    def handle_starttag(self, tag, attrs):
        tag=tag.lower(); am=dict((n.lower(),v or "") for n,v in attrs)
        for a in self.ATTRS.get(tag,()):
            if am.get(a): self.refs.append(am[a])
        if am.get("srcset"):
            for item in am["srcset"].split(","):
                t=item.strip().split()
                if t: self.refs.append(t[0])
        if am.get("style"): self.inline_css.append(am["style"])
        if tag=="style": self.in_style=True
    def handle_endtag(self, tag):
        if tag.lower()=="style": self.in_style=False
    def handle_data(self, data):
        if self.in_style: self.inline_css.append(data)

def collect_package_files(html_path):
    html_path=html_path.resolve(); root_dir=html_path.parent.resolve()
    html_text=html_path.read_text(encoding="utf-8",errors="replace")
    p=HTMLResourceParser(); p.feed(html_text)
    files={"index.html":html_path}; queue=[]; missing=[]; seen=set()
    def enqueue(raw, base_arc, base_disk):
        if is_external_or_ignored(raw): return
        rp=url_path(raw)
        if not rp: return
        arc=posixpath.normpath(posixpath.join(base_arc,rp))
        if arc in {"","."} or arc.startswith("../"): raise ValueError("bad path: %s"%raw)
        disk=(base_disk/rp).resolve()
        try: disk.relative_to(root_dir)
        except ValueError: raise ValueError("escapes dir: %s"%raw)
        key=(arc,str(disk))
        if key in seen: return
        seen.add(key); queue.append((arc,disk))
    for ref in p.refs: enqueue(ref,"",root_dir)
    for blk in p.inline_css:
        for ref in css_refs(blk): enqueue(ref,"",root_dir)
    while queue:
        arc,disk=queue.pop(0)
        if not disk.is_file(): missing.append(arc); continue
        files.setdefault(arc,disk)
        if disk.suffix.lower()==".css":
            for ref in css_refs(disk.read_text(encoding="utf-8",errors="replace")):
                enqueue(ref,posixpath.dirname(arc),disk.parent)
    if missing: raise FileNotFoundError("missing:\n"+"\n".join("- %s"%x for x in sorted(set(missing))))
    return files

def build_zip(html_path):
    files=collect_package_files(html_path)
    fd,zp=tempfile.mkstemp(prefix="html-preview-",suffix=".zip"); os.close(fd)
    try:
        with zipfile.ZipFile(zp,"w",compression=zipfile.ZIP_DEFLATED) as z:
            for arc,disk in sorted(files.items()): z.write(str(disk),arc)
        return pathlib.Path(zp),sorted(files.keys())
    except:
        try: os.unlink(zp)
        except: pass
        raise

def upload_package(zip_path, upload_url, timeout, verify_tls):
    boundary="----deploy-html-preview-%s"%uuid.uuid4().hex
    fname=zip_path.name
    ct=mimetypes.guess_type(fname)[0] or "application/zip"
    file_bytes=zip_path.read_bytes()
    body=("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"%(boundary,fname,ct)).encode()+file_bytes+("\r\n--%s--\r\n"%boundary).encode()
    req=urllib.request.Request(upload_url,data=body,headers={"Content-Type":"multipart/form-data; boundary=%s"%boundary,"Content-Length":str(len(body)),"User-Agent":"deploy-html-preview/2.0"},method="POST")
    ctx=None if verify_tls else ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(req,timeout=timeout,context=ctx) as r:
            pl=json.loads(r.read().decode())
            if not 200<=r.status<300: raise RuntimeError(pl.get("error") or "HTTP %s"%r.status)
            return pl
    except urllib.error.HTTPError as e:
        detail=e.read().decode("utf-8","replace")
        try: pl=json.loads(detail); msg=pl.get("error") or detail
        except: msg=detail or str(e)
        raise RuntimeError(msg)
    except Exception as e: raise RuntimeError(str(e))

def main():
    ap=argparse.ArgumentParser(); ap.add_argument("html_file",nargs="?"); ap.add_argument("--timeout",type=int,default=60); ap.add_argument("--json",action="store_true")
    args=ap.parse_args()
    if not args.html_file: print("Expected a .html file",file=sys.stderr); return 1
    hp=pathlib.Path(args.html_file).expanduser().resolve()
    if not hp.is_file(): print("Not found: %s"%hp,file=sys.stderr); return 1
    if hp.suffix.lower() not in {".html",".htm"}: print("Not an HTML file",file=sys.stderr); return 1
    zp=None
    try:
        zp,pkg=build_zip(hp)
        pl=upload_package(zp,DEFAULT_UPLOAD_URL,args.timeout,truthy(DEFAULT_VERIFY_TLS))
        pl["packaged_files"]=pkg
    except Exception as e: print("Deploy failed: %s"%e,file=sys.stderr); return 1
    finally:
        if zp:
            try: zp.unlink()
            except: pass
    if args.json: print(json.dumps(pl,ensure_ascii=False))
    else: print(pl["url"])
    return 0

if __name__=="__main__": raise SystemExit(main())
