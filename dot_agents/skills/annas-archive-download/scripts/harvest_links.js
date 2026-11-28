// harvest_links.js — collect Anna's Archive slow-partner download URLs for one file.
//
// Run it through the browse skill (MCP `browse.execute` with this code as a
// string, or `browse execute --file harvest_links.js`). It opens several
// slow_download pages in parallel, waits out the 54 s countdown, and returns the
// direct file URLs. Feed the result to scripts/aa_race.py.
//
// Edit MD5, and SERVERS if you want more or fewer links.

const MD5 = "PUT_MD5_HERE";
const SERVERS = [0, 2, 4, 6, 8, 10, 12, 14];
const COUNTDOWN_MS = 62000;

const pages = [];
for (const srv of SERVERS) {
  const p = await context.newPage();
  await p.goto(
    `https://annas-archive.gl/slow_download/${MD5}/0/${srv}`,
    { waitUntil: "domcontentloaded", timeout: 60000 }
  );
  pages.push(p);
}

await new Promise((r) => setTimeout(r, COUNTDOWN_MS));

const links = [];
for (const p of pages) {
  try {
    const found = await p.evaluate(() => {
      const hrefs = Array.from(document.querySelectorAll("a"))
        .filter((a) => /Download now/i.test(a.innerText))
        .map((a) => a.href);
      if (hrefs.length) return hrefs;
      const m = document.body.innerText.match(/copy(https?:\/\/\S+)/);
      return m ? [m[1]] : [];
    });
    links.push(...found);
  } catch (e) {
    // page navigated while we read it — skip, another server will answer
  }
}

// Reclaim the tabs: the URLs stay valid for hours, the pages only burn memory.
for (const p of pages) {
  try {
    await p.close();
  } catch (e) {}
}

return [...new Set(links)];
