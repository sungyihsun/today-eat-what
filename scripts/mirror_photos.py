# -*- coding: utf-8 -*-
"""
Mirror every Google-hosted restaurant photo (lh3.googleusercontent.com/...) into our own public Supabase
Storage bucket and rewrite index.html + supabase/restaurants-import.csv to point at the copies.

Why: those Google URLs expire after ~2-4 weeks, so the site lost its pictures every month. Our own copies
never expire. Re-runnable: only URLs still on googleusercontent.com are processed (new restaurants add
new ones); a URL that is already dead (403) is left untouched and reported.

Env: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY. Optional: MIRROR_LIMIT (process at most N URLs, for testing).
Nothing is rewritten for a URL unless its copy was uploaded AND fetched back from the public URL (HTTP 200).
"""
import concurrent.futures as cf, hashlib, io, json, os, re, sys, time, urllib.request, urllib.error

SB = os.environ["SUPABASE_URL"].rstrip("/")
KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
BUCKET = "restaurant-photos"
INDEX, CSV = "index.html", "supabase/restaurants-import.csv"
REPORT = "candidate-results/photo-mirror-report.json"
URL_RE = re.compile(r'https://[a-z0-9.-]*googleusercontent\.com/[^"\s,\}\]\\]+')
UA = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"}
MAX_SIDE = 720


def public_url(path):
    return f"{SB}/storage/v1/object/public/{BUCKET}/{path}"


def api(method, path, body=None, headers=None, retries=4):
    h = {"Authorization": f"Bearer {KEY}", "apikey": KEY}
    h.update(headers or {})
    for i in range(retries):
        req = urllib.request.Request(f"{SB}{path}", data=body, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and i < retries - 1:
                time.sleep(2 * (i + 1)); continue
            return e.code, e.read()
        except Exception as e:  # network hiccup
            if i < retries - 1:
                time.sleep(2 * (i + 1)); continue
            return 0, str(e).encode()


def ensure_bucket():
    code, body = api("POST", "/storage/v1/bucket", json.dumps({"id": BUCKET, "name": BUCKET, "public": True,
                     "file_size_limit": 2097152, "allowed_mime_types": ["image/webp"]}).encode(),
                     {"Content-Type": "application/json"})
    print("bucket:", code, body[:120])
    if code not in (200, 201, 400, 409):  # 400/409 = already exists
        sys.exit(f"cannot create bucket: {code} {body[:200]}")


def download(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def to_webp(raw):
    from PIL import Image
    im = Image.open(io.BytesIO(raw))
    im = im.convert("RGB")
    im.thumbnail((MAX_SIDE, MAX_SIDE))
    out = io.BytesIO()
    im.save(out, "WEBP", quality=78, method=4)
    return out.getvalue()


def process(url):
    path = hashlib.sha1(url.encode()).hexdigest()[:20] + ".webp"
    try:
        raw = download(url)
    except urllib.error.HTTPError as e:
        return url, None, f"download {e.code}"
    except Exception as e:
        return url, None, f"download {type(e).__name__}"
    try:
        data = to_webp(raw)
    except Exception as e:
        return url, None, f"convert {type(e).__name__}"
    code, body = api("POST", f"/storage/v1/object/{BUCKET}/{path}", data,
                     {"Content-Type": "image/webp", "x-upsert": "true", "cache-control": "max-age=31536000"})
    if code not in (200, 201):
        return url, None, f"upload {code} {body[:80]!r}"
    # read it back through the public URL before anyone is allowed to depend on it
    try:
        with urllib.request.urlopen(urllib.request.Request(public_url(path), method="HEAD"), timeout=30) as r:
            if r.status != 200:
                return url, None, f"verify {r.status}"
    except Exception as e:
        return url, None, f"verify {type(e).__name__}"
    return url, path, len(data)


def main():
    index = open(INDEX, encoding="utf-8").read()
    csv = open(CSV, encoding="utf-8").read()
    urls = sorted(set(URL_RE.findall(index)) | set(URL_RE.findall(csv)))
    if os.environ.get("MIRROR_LIMIT"):
        urls = urls[: int(os.environ["MIRROR_LIMIT"])]
    print(f"{len(urls)} Google-hosted photo URLs to mirror")
    ensure_bucket()
    mapping, failed, total_bytes = {}, {}, 0
    with cf.ThreadPoolExecutor(10) as ex:
        for n, (url, path, info) in enumerate(ex.map(process, urls), 1):
            if path:
                mapping[url] = public_url(path); total_bytes += info
            else:
                failed[url] = info
            if n % 250 == 0:
                print(f"  {n}/{len(urls)} ok={len(mapping)} failed={len(failed)} {total_bytes/1e6:.0f}MB", flush=True)
    for old, new in mapping.items():
        index = index.replace(old, new)
        csv = csv.replace(old, new)
    open(INDEX, "w", encoding="utf-8").write(index)
    open(CSV, "w", encoding="utf-8").write(csv)
    reasons = {}
    for r in failed.values():
        k = r.split(" ")[0] + " " + (r.split(" ")[1] if " " in r else "")
        reasons[k] = reasons.get(k, 0) + 1
    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    json.dump({"mirrored": len(mapping), "failed": len(failed), "bytes": total_bytes, "failure_reasons": reasons,
               "failed_sample": list(failed.items())[:20]}, open(REPORT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"mirrored {len(mapping)}, failed {len(failed)} {reasons}, {total_bytes/1e6:.0f}MB")


if __name__ == "__main__":
    main()
