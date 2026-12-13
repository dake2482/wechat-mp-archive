#!/usr/bin/env python3
"""微信公众号文章归档 · 命令行入口（不用网页界面）。

    python mp_archive.py article <文章链接> [更多链接 ...] [选项]     单篇下载，免登录
    python mp_archive.py login    [--check 公众号名]                 微信读书扫码登录
    python mp_archive.py account  <公众号名 | 文章链接> [选项]        全号下载（需先 login）

article 先直接访问文章页；被微信风控拦住（或没有正文）时，自动改走微信读书内部通道，
后者需要先 login。文件落在 <输出根目录>/<公众号名>/<日期_标题>/，默认导出
Markdown / HTML / TXT / PDF，图片下载到本地。PDF 由 ego lite 浏览器生成。

login 复用微信读书 App 的扫码协议（纯 HTTP，不经过浏览器）：二维码会在 ego lite 里打开，
用手机微信扫码确认。登录凭据保存在仓库下的 config.json（明文，已被 .gitignore 忽略）。
带 --check 时，登录后立刻做一次只读自检：搜索该公众号 → 拉第一页文章列表 → 取一篇正文。

account 用微信读书拿整个公众号的历史文章。能拿到的范围以微信读书里该号能翻到的为准。
中断后原样重跑即可续传：已导出的文章会跳过。遇到限流或连续失败会自动停下。

退出码：0 成功；1 有失败；2 用法错误；3 尚未登录微信读书；4 登录二维码过期或等待扫码超时；130 被 Ctrl+C 中断。
"""
import argparse
import datetime
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app  # noqa: E402

ALL_FORMATS = ("markdown", "html", "txt", "pdf")
FORMAT_EXT = {"markdown": ".md", "html": ".html", "txt": ".txt", "pdf": ".pdf"}
# 从一段粘贴的文本里也能把链接挑出来（微信「复制链接」常带标题和尾巴）
ARTICLE_URL_RE = re.compile(r"https?://mp\.weixin\.qq\.com/s[/?][^\s<>\"'（）()【】《》，。；]+")
# 连续这么多篇失败就停下，避免无意义地继续请求
MAX_CONSECUTIVE_FAILURES = 5


class LoginExpired(Exception):
    """登录二维码已过期，或等待扫码超时。"""


# ---------------------------------------------------------------- 通用

def parse_formats(text: str) -> set:
    formats = set()
    for item in (text or "").split(","):
        item = item.strip().lower()
        if not item:
            continue
        if item in ("md", "markdown"):
            formats.add("markdown")
        elif item in ("html", "htm"):
            formats.add("html")
        elif item in ("txt", "pdf"):
            formats.add(item)
        else:
            raise SystemExit(f"不认识的导出格式：{item}（可选 markdown / html / txt / pdf）")
    return formats or set(ALL_FORMATS)


def _norm(name: str) -> str:
    return re.sub(r"\s+", "", name or "").lower()


def _article_fname(art: dict) -> str:
    """与 app._export_one 的命名规则保持一致：<日期>_<标题>。"""
    date = art.get("create_time") or ""
    if not date and art.get("time"):
        try:
            date = datetime.datetime.fromtimestamp(int(art["time"])).strftime("%Y-%m-%d")
        except Exception:
            date = ""
    safe = app.sanitize(art["title"])
    return f"{date}_{safe}" if date else safe


def load_cookie() -> str:
    app.load_config()
    return app.weread_cookie(app.CONFIG)


def looks_rate_limited(msg: str) -> bool:
    return any(k in msg for k in ("HTTP 499", "HTTP 429", "-2014"))


# ---------------------------------------------------------------- article：单篇下载

def fetch_article_page(url: str) -> str:
    """取一篇文章的完整页面：先直访；被风控拦住或没有正文时，改走微信读书内部通道。"""
    diag = ""
    try:
        raw_html = app.fetch_article_html_direct(url)
        if app.extract_content_html(raw_html):
            return raw_html
        diag = app._diagnose_article_html(raw_html)
    except Exception as e:
        diag = app._brief_err(e)
    cookie = load_cookie()
    if not cookie:
        raise RuntimeError(f"直接访问没拿到正文（{diag}）；登录微信读书后可改走它的通道："
                           f"python mp_archive.py login")
    print(f"    直接访问没拿到正文（{diag}），改走微信读书通道 …")
    return app.fetch_article_html_via_weread(url, cookie)


def cmd_article(args) -> int:
    formats = parse_formats(args.formats)
    root = Path(args.out) if args.out else app.OUTPUT_ROOT
    layout = "flat" if args.flat else "subdir"
    urls = []
    for text in args.urls:
        for url in ARTICLE_URL_RE.findall(text):
            url = url.rstrip(".,;:!?")
            if url not in urls:
                urls.append(url)
    if not urls:
        print("没有找到公众号文章链接（应形如 https://mp.weixin.qq.com/s/... ）")
        return 2

    done, failed = [], []
    for i, url in enumerate(urls, 1):
        try:
            raw_html = fetch_article_page(url)
            canonical = app.extract_meta(raw_html, "og:url") or url    # 短链换成完整的原文地址
            mp_name = app._extract_mp_name_from_article_html(raw_html) or "未识别公众号"
            info = app.export_url_article(canonical, root / app.sanitize(mp_name), formats, layout,
                                          download_images=not args.no_images, raw_html=raw_html)
            print(f"[{i}/{len(urls)}] {info['title'][:60]}")
            for line in info["logs"]:
                print(f"    {line}")
            print(f"    已保存：{info['dir']}")
            done.append(info)
        except Exception as e:
            print(f"[{i}/{len(urls)}] 失败：{url[:70]}\n    原因：{e}")
            failed.append((url, str(e)))
            if looks_rate_limited(str(e)):
                print("\n微信读书返回了限流信号，继续请求只会加重限制，已停止。建议静默 30~60 分钟后再试。")
                break
        if i < len(urls):
            time.sleep(1.2)    # 与网页版一致：篇与篇之间停一下，降低风控概率

    print(f"\n完成：成功 {len(done)}/{len(urls)} 篇")
    for info in done:
        print(f"  成功  {info['title'][:40]}  →  {info['dir']}")
    for url, reason in failed:
        print(f"  失败  {url[:70]}  →  {reason}")
    return 1 if failed else 0


# ---------------------------------------------------------------- login：微信读书扫码登录

def _write_qr_page(b64: str) -> Path:
    """把登录二维码写成一个本地网页，方便在 ego lite 里打开给用户扫。"""
    page = Path(tempfile.gettempdir()) / "wechat-mp-archive-login.html"
    page.write_text(
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<title>微信读书扫码登录</title>'
        '<style>body{font-family:-apple-system,"PingFang SC",sans-serif;text-align:center;'
        'background:#f6f7f9;margin:0;padding:48px 16px}'
        '.card{background:#fff;border-radius:12px;box-shadow:0 2px 12px rgba(0,0,0,.08);'
        'display:inline-block;padding:28px 32px}'
        'img{width:320px;height:320px;display:block}'
        'h1{font-size:20px;margin:0 0 6px}p{color:#666;margin:8px 0 0;font-size:14px}</style></head>'
        '<body><div class="card"><h1>微信读书扫码登录</h1>'
        f'<img src="data:image/jpeg;base64,{b64}" alt="登录二维码">'
        '<p>用手机微信扫码，然后在手机上点「确认登录」</p>'
        '<p>二维码几分钟内有效，过期后让 Agent 重新生成</p>'
        '</div></body></html>', encoding="utf-8")
    return page


def _wait_scan(sess: requests.Session, uuid_val: str, timeout: int) -> dict:
    """长轮询等待扫码确认，成功返回换凭据用的响应，过期或超时抛 LoginExpired。"""
    url = f"https://long.open.weixin.qq.com/connect/l/qrconnect?f=json&uuid={uuid_val}"
    start, last = time.time(), None
    while time.time() - start < timeout:
        try:
            res = sess.get(url, headers={"User-Agent": app.UA}, timeout=28).json()
            code = res.get("wx_errcode", res.get("errcode"))
            if code == 405:
                return app._weread_exchange_token(sess, res.get("wx_code"))
            if code in (402, 403):
                raise LoginExpired("二维码已过期")
            state = "已扫码，请在手机上点「确认登录」 …" if code == 404 else "等待扫码 …"
        except LoginExpired:
            raise
        except requests.RequestException as e:
            state = f"网络波动，重试中（{e.__class__.__name__}）"
        except ValueError:
            state = "返回内容异常，重试中 …"
        if state != last:
            print(f"  {state}", flush=True)
            last = state
    raise LoginExpired("等待扫码超时")


def run_check(cookie: str, name: str) -> int:
    """登录后的只读自检：搜索公众号 → 拉第一页文章列表 → 取一篇正文。不改任何数据。"""
    print(f"\n=== 自检：{name} ===", flush=True)
    try:
        matches = app.search_mp_accounts(cookie, name)
        articles, got_name = [], ""
        if matches:
            exact = [m for m in matches if _norm(m[1]) == _norm(name)]
            book_id, mp_name = (exact or matches)[0]
            print(f"2 使用：{book_id}" + (f"（{mp_name}）" if mp_name else ""))
            articles, got_name = app.fetch_all_articles(cookie, book_id, max_articles=5)
    except RuntimeError as e:
        print(f"失败 → {e}")
        return 1
    print(f"1 搜索公众号：{len(matches)} 个结果")
    for book_id, title in matches[:5]:
        print(f"     {book_id}  {title}")
    if not matches:
        print("   -> 没搜到公众号，自检中止")
        return 1
    print(f"3 文章列表：拿到 {len(articles)} 篇" + (f"，公众号名：{got_name}" if got_name else ""))
    if not articles:
        return 1
    art = articles[0]
    print(f"   第一篇：{art['title'][:40]}")
    try:
        html = app.fetch_article_html(cookie, art["review_id"])
        body = app.extract_content_html(html)
        print(f"4 正文：{'成功' if body else '失败'}（页面 {len(html)} 字节，正文 {len(body)} 字节，"
              f"原文链接 {'有' if app.extract_meta(html, 'og:url') else '无'}）")
    except Exception as e:
        print(f"4 正文：失败 → {e}")
        return 1
    return 0


def cmd_login(args) -> int:
    sess = requests.Session()
    sess.trust_env = False
    try:
        qr = app._weread_qr_data(sess)
    except Exception as e:
        print(f"获取登录二维码失败：{e}")
        return 1
    uuid_val = qr.get("uuid", "")
    b64 = (qr.get("qrcode") or {}).get("qrcodebase64", "")
    if not uuid_val or not b64:
        print("获取登录二维码失败：接口没有返回二维码")
        return 1
    page = _write_qr_page(b64)
    print("登录二维码已在 ego lite 中打开。没看到的话，手动打开这个文件：")
    print(f"    {page}")
    app.open_in_ego_lite(page.as_uri())
    try:
        info = _wait_scan(sess, uuid_val, args.timeout)
    except LoginExpired as e:
        print(f"{e}。重新运行一次 login 即可生成新的二维码。")
        return 4
    vid = info.get("vid")
    if not vid or not info.get("accessToken"):
        print("登录没有成功：微信读书没有返回登录凭据。")
        return 1
    app.load_config()
    app.save_weread_login(info, f"wr_vid={vid}; wr_skey={info.get('skey') or info.get('accessToken', '')}; "
                                f"wr_rt={info.get('refreshToken', '')}")
    try:
        os.chmod(app.CONFIG_FILE, 0o600)     # 登录凭据是明文，只让本机当前用户可读
    except OSError:
        pass
    print(f"登录成功：{(info.get('user') or {}).get('name') or vid}")
    print(f"登录凭据已保存到 {app.CONFIG_FILE}（明文，已被 .gitignore 忽略）")
    if args.check:
        return run_check(app.weread_cookie(app.CONFIG), args.check)
    return 0


# ---------------------------------------------------------------- account：全号下载

def resolve_account(cookie: str, keyword: str):
    """把公众号名 / 文章链接 / MP_WXS_id 解析成 (book_id, 名称)。有歧义时返回 None 让调用方停下。"""
    keyword = (keyword or "").strip()
    if keyword.startswith("MP_WXS_") or keyword.startswith(("http://", "https://")):
        book_id, _ = app.resolve_book_id(cookie, keyword)
        return book_id, app.weread_mp_name(cookie, book_id)
    matches = app.search_mp_accounts(cookie, keyword)
    if not matches:
        print(f"没有找到公众号：{keyword}")
        return None
    exact = [m for m in matches if _norm(m[1]) == _norm(keyword)]
    if exact:
        return exact[0]
    if len(matches) == 1:
        print(f"注意：没有名称完全一致的结果，使用唯一相近的「{matches[0][1]}」")
        return matches[0]
    print(f"「{keyword}」对应多个公众号，没有名称完全一致的，请确认是哪一个（或改用文章链接）：")
    for book_id, title in matches:
        print(f"    {book_id}  {title}")
    return None


def cmd_account(args) -> int:
    cookie = load_cookie()
    if not cookie:
        print("还没有登录微信读书。先扫码登录：python mp_archive.py login")
        return 3
    formats = parse_formats(args.formats)
    root = Path(args.out) if args.out else app.OUTPUT_ROOT
    layout = "flat" if args.flat else "subdir"
    if args.since:
        try:
            datetime.datetime.strptime(args.since, "%Y-%m-%d")
        except ValueError:
            print("--since 的日期格式应为 YYYY-MM-DD")
            return 2

    try:
        resolved = resolve_account(cookie, args.name)
    except RuntimeError as e:
        print(e)
        return 1
    if not resolved:
        return 1
    book_id, mp_name = resolved
    print(f"公众号：{book_id}" + (f"（{mp_name}）" if mp_name else ""))
    if args.since:
        print(f"只要 {args.since} 及以后的文章")

    try:
        articles, got_name = app.fetch_all_articles(cookie, book_id, max_articles=args.limit,
                                                    date_from=args.since)
    except Exception as e:
        print(f"拉取文章列表失败：{e}")
        if looks_rate_limited(str(e)):
            print("这是微信读书的频率限流：请静默 30~60 分钟后再试，期间不要反复重跑。")
        return 1
    if args.limit:
        articles = articles[:args.limit]
    mp_name = mp_name or got_name or book_id
    if not articles:
        print("没有拿到任何文章。")
        return 1

    fmt = lambda ts: datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else "?"
    times = [int(a.get("time") or 0) for a in articles]
    print(f"共 {len(articles)} 篇（{fmt(min(times))} ~ {fmt(max(times))}）")
    if args.list_only:
        for i, art in enumerate(articles, 1):
            print(f"  {i:>4}. [{fmt(int(art.get('time') or 0))}] {art['title'][:50]}")
        return 0

    out_dir = root / app.sanitize(mp_name)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"输出目录：{out_dir}")

    def save_manifest():
        """清单落盘：中途断了，下次也知道这个号有哪些文章、哪些已经处理过。"""
        rows = [{"title": a.get("title", ""), "date": fmt(int(a.get("time") or 0)) if a.get("time") else "",
                 "url": a.get("url", ""), "review_id": a.get("review_id", "")} for a in articles]
        (out_dir / "文章清单.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")

    save_manifest()
    if not args.no_short_urls or args.links_only:
        todo = sum(1 for a in articles if not a.get("url"))
        print(f"补全原文链接：{todo} 篇（逐篇读取，约 1 篇/秒）…", flush=True)
        app.attach_short_urls(cookie, articles, save_path=out_dir / "文章链接.txt")
        save_manifest()
        got = sum(1 for a in articles if a.get("url"))
        print(f"原文链接：{got}/{len(articles)} 篇，清单已保存到 {out_dir / '文章链接.txt'}")
    if args.links_only:
        print(f"已仅导出链接与清单（共 {len(articles)} 篇），输出目录：{out_dir}")
        return 0

    def exported(fname: str) -> bool:
        base = out_dir if layout == "flat" else out_dir / fname
        return all((base / f"{fname}{FORMAT_EXT[f]}").is_file() for f in formats)

    ok = skipped = consecutive_fail = 0
    failures, stopped = [], ""
    total = len(articles)
    print(f"开始导出：格式 {', '.join(sorted(formats))}，图片{'不下载' if args.no_images else '下载到本地'}", flush=True)
    try:
        for i, art in enumerate(articles, 1):
            fname = _article_fname(art)
            if not args.force and exported(fname):
                skipped += 1
                continue
            try:
                _, _, logs = app._export_one(art, out_dir, formats, {}, layout,
                                             download_images=not args.no_images, cookie=cookie)
                ok += 1
                consecutive_fail = 0
                print(f"[{i}/{total}] {art['title'][:44]}")
                for line in logs:
                    print(f"    {line}")
            except Exception as e:
                consecutive_fail += 1
                failures.append((art["title"], str(e)))
                print(f"[{i}/{total}] 失败：{art['title'][:44]}\n    原因：{e}")
                if looks_rate_limited(str(e)):
                    stopped = "微信读书返回了限流信号，继续请求只会加重限制"
                    break
                if consecutive_fail >= MAX_CONSECUTIVE_FAILURES:
                    stopped = f"连续 {MAX_CONSECUTIVE_FAILURES} 篇失败"
                    break
            if i < total:
                time.sleep(1.2)    # 与网页版一致：篇与篇之间停一下，降低风控概率
    except KeyboardInterrupt:
        print(f"\n已中断：新导出 {ok} 篇，跳过 {skipped} 篇，失败 {len(failures)} 篇。原样重跑即可续传。")
        return 130

    if stopped:
        print(f"\n已提前停止（{stopped}）。已导出的都保留着"
              + ("。建议静默 30~60 分钟后原样重跑，已导出的会跳过。" if "限流" in stopped else "，排查后原样重跑即可续传。"))
    print(f"\n{'完成' if not stopped else '本次结果'}：新导出 {ok} 篇，此前已导出跳过 {skipped} 篇，失败 {len(failures)} 篇")
    print(f"输出目录：{out_dir}")
    for title, reason in failures:
        print(f"  失败  {title[:44]}  →  {reason}")
    return 1 if (failures or stopped) else 0


# ---------------------------------------------------------------- 入口

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="mp_archive.py",
        description="微信公众号文章归档（命令行）。不带子命令时显示本帮助。")
    sub = parser.add_subparsers(dest="command", metavar="子命令")

    def add_export_options(p):
        p.add_argument("--out", help="输出根目录（默认是仓库下的 output/）")
        p.add_argument("--formats", default=",".join(ALL_FORMATS),
                       help="导出格式，逗号分隔（默认 markdown,html,txt,pdf）")
        p.add_argument("--no-images", action="store_true", help="不下载图片，正文保留远程图片地址")
        p.add_argument("--flat", action="store_true", help="平铺到公众号目录下，不建「日期_标题」子文件夹")

    p_article = sub.add_parser("article", help="单篇下载：给文章链接；直访被拦时自动改走微信读书")
    p_article.add_argument("urls", nargs="+", metavar="链接", help="公众号文章链接，可一次给多个")
    add_export_options(p_article)
    p_article.set_defaults(func=cmd_article)

    p_login = sub.add_parser("login", help="微信读书扫码登录（二维码在 ego lite 里打开）")
    p_login.add_argument("--check", metavar="公众号名", help="登录后立刻做一次只读自检：搜索 → 列表 → 取一篇正文")
    p_login.add_argument("--timeout", type=int, default=300, help="最多等多少秒扫码（默认 300）")
    p_login.set_defaults(func=cmd_login)

    p_account = sub.add_parser("account", help="全号下载：给公众号名、文章链接或 MP_WXS_id（需先 login）")
    p_account.add_argument("name", metavar="公众号", help="公众号名 / 该号任意文章链接 / MP_WXS_id")
    add_export_options(p_account)
    p_account.add_argument("--limit", type=int, default=0, help="只处理最新的 N 篇（默认全部）")
    p_account.add_argument("--since", help="只要这个日期及以后的文章，格式 YYYY-MM-DD")
    p_account.add_argument("--list-only", action="store_true", help="只列出文章清单，不下载")
    p_account.add_argument("--links-only", action="store_true", help="拉取文章列表并补全原文链接，落盘后停止（不下载正文）")
    p_account.add_argument("--no-short-urls", action="store_true", help="不逐篇补全原文链接")
    p_account.add_argument("--force", action="store_true", help="已导出的文章也重新导出")
    p_account.set_defaults(func=cmd_account)

    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
