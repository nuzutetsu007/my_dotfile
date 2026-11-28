---
name: annas-archive-download
description: 从 Anna's Archive（annas-archive.gl / .org / .se）找书并稳定下载 EPUB、PDF、MOBI 等电子书，用多线路并行竞速绕过慢速服务器限速和断流。用户提到 annas-archive、安娜档案、找书/下书/下载电子书、要某本书的 epub/pdf、下载卡住或中断、"下载失败/断流/速度只有几 KB"、"换条线路重试" 时都要使用本 skill，即使他们没说出 Anna's Archive 这个名字。
---

# Anna's Archive 稳定下载

Anna's Archive 的免费下载走 "Slow Partner Server"：**不支持 HTTP Range**（断了不能续传）、按连接限速（2–10 KB/s）、部分主机传到一半直接静默。所以"下到 99% 断了"是常态，单线程重试是最差的策略。

**核心策略：一开始就同时开多条线路，谁先完整下完谁赢。** 单条线路成功率也许只有 30%，但 6–8 条并行时至少一条跑完的概率接近 1。配套脚本 `scripts/aa_race.py` 就做这件事：并行下载、低速/停滞自动掐断换线、结构校验、先到先得。

## 工作流

### 0. 先判断需求
确认书名、作者、语言、格式（用户常只说书名）。中文书优先 `zh` + EPUB；没有 EPUB 再退 PDF/MOBI。搜索时用书名关键词，作者名用来消歧。

### 1. 过 DDoS-Guard（必须用浏览器）
`annas-archive.gl` 有 DDoS-Guard JS 校验，curl 会被拦。用 `browse` skill 打开站点：

```js
await page.goto("https://annas-archive.gl/search?q=" + encodeURIComponent("学会提问") + "&ext=epub")
```

首次请求可能落到 `?check=1` 的 "Checking your browser" 页，等 5–10 秒会自动放行（页面脚本加载成功后 URL 会变成正常搜索页）。若被广告拦截器挡住 `check.ddos-guard.net` 会一直卡住——这时让用户对该站关闭拦截器，或换浏览器配置。

### 2. 挑结果
`&ext=epub` 可预筛格式。从结果里选：
- 语言/版本对得上（如"原书第12版"、第二版）
- 有 `EPUB · x MB` 标记
- 保存数（Save）高的通常排版更好

记下 `/md5/<hash>`。

### 3. 一次性收多条直链（关键步骤）
`/md5/<hash>` 页面上 "Slow Partner Server #1…#17" 每个都是独立主机 + 独立 token，也就是天然的备用线路。**不要一次只开一个**：并行打开 6–8 个 `slow_download` 页面，等过 54 秒倒计时，再统一收集直链。

MCP 下直接在 `browse.execute` 里跑（也可用 `scripts/harvest_links.js`，改掉里面的 MD5）：

```js
const MD5 = "<hash>";
const pages = [];
for (const srv of [0, 2, 4, 6, 8, 10, 12, 14]) {
  const p = await context.newPage();
  await p.goto(`https://annas-archive.gl/slow_download/${MD5}/0/${srv}`, { waitUntil: "domcontentloaded" });
  pages.push(p);
}
await new Promise(r => setTimeout(r, 62000));   // 倒计时 54s，留余量
const links = [];
for (const p of pages) {
  try {
    const got = await p.evaluate(() => {
      const a = Array.from(document.querySelectorAll("a")).filter(x => /Download now/i.test(x.innerText)).map(x => x.href);
      if (a.length) return a;
      const m = document.body.innerText.match(/copy(https?:\/\/\S+)/);
      return m ? [m[1]] : [];
    });
    links.push(...got);
  } catch (e) {}
}
for (const p of pages) { try { await p.close(); } catch (e) {} }   // 立刻回收标签
return [...new Set(links)];
```

**收完链接马上关标签**：这些页面每个都有倒计时脚本和轮询，8 个标签放着就是几百 MB 内存。链接本身拿到后与页面无关（有效期数小时），所以 `links` 收集完就在同一个 `execute` 里 `p.close()` 掉全部临时页。整个流程结束再 `session_reset` 释放会话。

要点：
- 有些服务器给的是 `copy http://45.3.63.28:6060/...` 形式的直链，用正则抓。
- 页面会自动刷新一次，读取时可能抛 `Execution context was destroyed`，`try/catch` 跳过即可，别的服务器照样有链接。
- 链接有效期数小时；**同一服务器同时只下 1 个文件**，但不同服务器可以并行。
- 服务器 #1 常常是最稳的（`wbsg8v.xyz`，约 2–10 KB/s 但不断），`momot.rs` 更快但容易断——正好互补，别只留一条。

### 4. 并行竞速下载
把链接写进文件，一条一行，交给 `scripts/aa_race.py`：

```bash
python3 ~/.agents/skills/annas-archive-download/scripts/aa_race.py \
  --out "/home/user/Downloads/学会提问.epub" \
  --expect .epub \
  --jobs 8 --deadline 1800 \
  urls.txt
```

它做的事：
- 每条线路一个线程，失败自动重试；停滞（20 s 内低于 1 KB/s）或读超时立即掐断换线
- 校验 `Content-Length`，再用 `zipfile.testzip()` / EPUB `mimetype` / PDF `%%EOF` / MOBI `BOOKMOBI` 做结构校验，截断文件不会被误判成功
- 第一个通过校验的副本原子落到 `--out`，其余线程停止并清理 `.part` 文件
- 结束时打印 JSON：`path / bytes / sha256 / winner / seconds`

后台跑更省事（下载常需几分钟到十几分钟）：

```bash
nohup python3 .../aa_race.py --out out.epub --expect .epub urls.txt > race.log 2>&1 &
```

### 5. 校验与交付
脚本已做结构校验；交付前再确认书名/作者元数据（EPUB 读 `content.opf` 的 `dc:title`/`dc:creator`），然后复制到 `~/Downloads` 并告知用户路径、大小、sha256。需要发手机就用 `localsend` skill。

## 排障

| 现象 | 处理 |
|---|---|
| 所有线路都 `stalled` / 短读 | 重新收一批**新链接**（token 会刷新）再跑；不要用旧链接反复重试 |
| `verification failed: bad zip` | 文件被截断，属于正常失败，换线继续 |
| 拿到的是 HTML 页面 | 链接过期或被重定向到提示页，重新 harvest |
| 快速服务器跳到 `fast_download_not_member` | 快速通道要会员，直接用慢速线路并行竞速 |
| 想用种子 | `pilimi-zlib2-*.torrent` 是几百 GB 的单 tar，无法只取一个文件，别走这条路 |
| 完全找不到该书 | 换关键词/作者名，或用 `&ext=` 之外的筛选；也可查 LibGen 镜像 |

## 经验数值
- 慢速线路单连接：2–10 KB/s；1 MB 的书单线约 2–10 分钟
- 断点位置随机（常见 200–800 KB 处），所以并行比续传有效
- 8 条线路并行时，1–3 MB 的书通常 2–5 分钟能拿到一份完整副本
