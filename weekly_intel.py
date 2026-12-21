from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

DEFAULT_GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
MAX_SEEN_FINGERPRINTS = 500
_ITEM_CITE_RE = re.compile(r"\[Item\s+(\d+)\]", flags=re.IGNORECASE)


def load_dotenv(env_path: Path) -> None:
    """Load simple KEY=VALUE lines from .env without overriding existing env vars."""
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


def normalize_title(title: str) -> str:
    """Normalize headline text for stable SHA-256 deduplication across runs."""
    s = (title or "").strip()
    if " - " in s:
        s = s.rsplit(" - ", 1)[0]
    s = s.lower()
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def article_fingerprint(title: str) -> str:
    """Return a compact SHA-256 fingerprint for a normalized article headline."""
    return hashlib.sha256(normalize_title(title).encode("utf-8")).hexdigest()[:16]


def detect_triggers(text: str, keywords: List[str]) -> List[str]:
    """Detect M&A, leadership, or guidance trigger keywords in a headline."""
    low = (text or "").lower()
    matched: List[str] = []
    for kw in keywords:
        k = (kw or "").strip().lower()
        if not k:
            continue
        if len(k) <= 4:
            if re.search(rf"\b{re.escape(k)}\b", low):
                matched.append(k)
        elif k in low:
            matched.append(k)
    return matched


def fetch_market_snapshot(ticker: str, timeout: int = 15) -> Dict[str, Any]:
    """Fetch 1-month daily price series from Yahoo Finance chart API (zero external deps)."""
    if not ticker:
        return {"ticker": ticker, "error": "Missing ticker"}
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(ticker)}?range=1mo&interval=1d"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        results = (payload.get("chart") or {}).get("result") or []
        if not results:
            return {"ticker": ticker, "error": "No chart data"}
        res = results[0]
        meta = res.get("meta") or {}
        closes_raw = (((res.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
        closes = [float(c) for c in closes_raw if c is not None]
        if not closes:
            price = meta.get("regularMarketPrice")
            return {
                "ticker": ticker,
                "price": round(float(price), 2) if price is not None else None,
                "currency": meta.get("currency") or "",
                "move_5d_pct": None,
                "high_1m": None,
                "low_1m": None,
            }
        latest = closes[-1]
        ref_idx = max(0, len(closes) - 6)
        ref_close = closes[ref_idx]
        move_5d = round(((latest - ref_close) / ref_close) * 100.0, 2) if ref_close else None
        return {
            "ticker": ticker,
            "price": round(latest, 2),
            "currency": meta.get("currency") or "",
            "move_5d_pct": move_5d,
            "high_1m": round(max(closes), 2),
            "low_1m": round(min(closes), 2),
        }
    except Exception as exc:
        return {"ticker": ticker, "error": str(exc)}


def fetch_rss_headlines(query: str, max_items: int = 4, timeout: int = 15) -> List[Dict[str, str]]:
    """Fetch recent news headlines from Google News RSS search."""
    url = (
        "https://news.google.com/rss/search?"
        f"q={urllib.parse.quote(query)}&hl=en-US&gl=US&ceid=US:en"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    items: List[Dict[str, str]] = []
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
        for node in root.findall("./channel/item")[:max_items]:
            title = (node.findtext("title") or "").strip()
            link = (node.findtext("link") or "").strip()
            pub_date = (node.findtext("pubDate") or "").strip()
            source_el = node.find("source")
            source = (source_el.text or "").strip() if source_el is not None else ""
            if not source and " - " in title:
                source = title.rsplit(" - ", 1)[1].strip()
            if title:
                items.append(
                    {
                        "title": title,
                        "link": link,
                        "pub_date": pub_date,
                        "source": source or "Google News",
                    }
                )
    except Exception:
        return []
    return items


def collect_live_observations(targets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collect market snapshots and RSS headlines for all configured watchlist targets."""
    observations: List[Dict[str, Any]] = []
    for t in targets:
        name = str(t.get("name") or "").strip()
        ticker = str(t.get("ticker") or "").strip()
        sector = str(t.get("sector") or "").strip()
        queries = t.get("queries") or [f"{name} acquisition OR strategy"]
        market = fetch_market_snapshot(ticker)
        articles: List[Dict[str, str]] = []
        for q in queries:
            articles.extend(fetch_rss_headlines(str(q), max_items=4))
        observations.append(
            {
                "name": name,
                "ticker": ticker,
                "sector": sector,
                "market": market,
                "articles": articles,
            }
        )
    return observations


def compute_weekly_diff(
    raw_observations: List[Dict[str, Any]],
    prev_state: Dict[str, Any],
    config: Dict[str, Any],
    run_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """Compare current observations against prior snapshot to isolate only new deltas."""
    timestamp = run_utc or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    alert_threshold = float(config.get("alert_move_pct", 4.0))
    keywords = list(config.get("trigger_keywords") or [])

    prev_prices: Dict[str, float] = {
        str(k): float(v)
        for k, v in (prev_state.get("prices") or {}).items()
        if v is not None
    }
    seen_list: List[str] = [str(x) for x in (prev_state.get("seen_articles") or []) if x]
    seen_set: Set[str] = set(seen_list)
    run_seen_set: Set[str] = set()

    next_prices: Dict[str, float] = dict(prev_prices)
    new_fingerprints: List[str] = []

    market_rows: List[Dict[str, Any]] = []
    new_items: List[Dict[str, Any]] = []
    alerts: List[Dict[str, Any]] = []
    suppressed_seen_count = 0
    total_fetched_count = 0
    item_counter = 0

    for obs in raw_observations:
        name = str(obs.get("name") or "")
        ticker = str(obs.get("ticker") or "")
        sector = str(obs.get("sector") or "")
        mkt = obs.get("market") or {}
        price = mkt.get("price")
        currency = str(mkt.get("currency") or "")
        move_5d_pct = mkt.get("move_5d_pct")

        delta_since_last: Optional[float] = None
        if price is not None:
            price_f = float(price)
            if ticker in prev_prices and prev_prices[ticker]:
                delta_since_last = round(
                    ((price_f - prev_prices[ticker]) / prev_prices[ticker]) * 100.0, 2
                )
            next_prices[ticker] = round(price_f, 2)

        effective_move = delta_since_last if delta_since_last is not None else move_5d_pct
        is_price_alert = (
            effective_move is not None and abs(float(effective_move)) >= alert_threshold
        )
        if is_price_alert:
            alerts.append(
                {
                    "kind": "PRICE_MOVE",
                    "company": name,
                    "ticker": ticker,
                    "detail": (
                        f"{float(effective_move):+.2f}% "
                        f"({'since last run' if delta_since_last is not None else '5-day move'})"
                    ),
                }
            )

        market_rows.append(
            {
                "name": name,
                "ticker": ticker,
                "sector": sector,
                "price": price,
                "currency": currency,
                "prev_price": prev_prices.get(ticker),
                "delta_since_last_run_pct": delta_since_last,
                "move_5d_pct": move_5d_pct,
                "high_1m": mkt.get("high_1m"),
                "low_1m": mkt.get("low_1m"),
                "is_alert": is_price_alert,
                "error": mkt.get("error"),
            }
        )

        for art in obs.get("articles") or []:
            title = str(art.get("title") or "").strip()
            if not title:
                continue
            total_fetched_count += 1
            fp = article_fingerprint(title)
            if fp in seen_set:
                suppressed_seen_count += 1
                continue
            if fp in run_seen_set:
                continue
            run_seen_set.add(fp)
            new_fingerprints.append(fp)

            item_counter += 1
            triggers = detect_triggers(title, keywords)
            item_obj = {
                "item_id": item_counter,
                "fingerprint": fp,
                "company": name,
                "ticker": ticker,
                "sector": sector,
                "title": title,
                "link": str(art.get("link") or "").strip(),
                "source": str(art.get("source") or "News").strip(),
                "pub_date": str(art.get("pub_date") or "").strip(),
                "triggers": triggers,
            }
            new_items.append(item_obj)
            if triggers:
                alerts.append(
                    {
                        "kind": "MA_TRIGGER",
                        "company": name,
                        "ticker": ticker,
                        "item_id": item_counter,
                        "detail": f"[Item {item_counter}] Keywords: {', '.join(triggers)} — {title}",
                    }
                )

    merged_seen = (new_fingerprints + seen_list)[:MAX_SEEN_FINGERPRINTS]
    next_state = {
        "last_run_utc": timestamp,
        "prices": next_prices,
        "seen_articles": merged_seen,
    }

    return {
        "run_utc": timestamp,
        "prev_run_utc": prev_state.get("last_run_utc"),
        "alert_move_pct": alert_threshold,
        "targets_count": len(raw_observations),
        "total_fetched_count": total_fetched_count,
        "suppressed_seen_count": suppressed_seen_count,
        "new_items": new_items,
        "alerts": alerts,
        "market_rows": market_rows,
        "next_state": next_state,
    }


def verify_item_citations(text: str, valid_ids: Set[int]) -> Tuple[bool, Set[int], Set[int]]:
    """Verify every [Item N] citation in the executive summary maps to a real delta item."""
    cited = {int(m) for m in _ITEM_CITE_RE.findall(text or "")}
    invalid = {i for i in cited if i not in valid_ids}
    if not valid_ids:
        return (len(invalid) == 0, cited, invalid)
    passed = len(invalid) == 0 and len(cited) > 0
    return (passed, cited, invalid)


def build_deterministic_summary(diff_result: Dict[str, Any]) -> str:
    """Create a reliable, zero-hallucination bullet summary strictly grounded in delta items."""
    bullets: List[str] = []
    for alert in diff_result.get("alerts") or []:
        if alert["kind"] == "PRICE_MOVE":
            bullets.append(
                f"- **Price Alert — {alert['company']} ({alert['ticker']}):** {alert['detail']}."
            )
    trigger_items = [it for it in diff_result.get("new_items") or [] if it.get("triggers")]
    other_items = [it for it in diff_result.get("new_items") or [] if not it.get("triggers")]
    for it in (trigger_items + other_items)[:5]:
        tag = f" *(triggers: {', '.join(it['triggers'])})*" if it.get("triggers") else ""
        bullets.append(
            f"- **{it['company']} ({it['ticker']}):** {it['title']}{tag} [Item {it['item_id']}]"
        )
    if not bullets:
        bullets.append(
            "- No new headlines or threshold-breaching price moves since the previous snapshot."
        )
    return "\n".join(bullets)


def synthesize_executive_summary(
    diff_result: Dict[str, Any],
    api_key: Optional[str] = None,
    model: str = DEFAULT_GEMINI_MODEL,
) -> Tuple[str, str, str]:
    """Generate executive takeaways (optional Gemini REST + deterministic citation gate fallback)."""
    new_items = diff_result.get("new_items") or []
    valid_ids = {int(it["item_id"]) for it in new_items}
    key = api_key if api_key is not None else os.environ.get("GEMINI_API_KEY")

    if not key or not new_items:
        summary = build_deterministic_summary(diff_result)
        passed, _, _ = verify_item_citations(summary, valid_ids)
        return (
            summary,
            "PASS" if passed else "FAIL",
            "deterministic-delta (no API key)" if not key else "deterministic-delta (no new items)",
        )

    item_lines = [
        f"[Item {it['item_id']}] {it['company']} ({it['ticker']}): {it['title']} "
        f"(Source: {it['source']}; Triggers: {', '.join(it['triggers']) or 'none'})"
        for it in new_items[:20]
    ]
    alert_lines = [
        f"- {a['company']} ({a['ticker']}): {a['detail']}"
        for a in diff_result.get("alerts") or []
        if a["kind"] == "PRICE_MOVE"
    ]
    prompt = (
        "You are an M&A & Strategy intelligence analyst writing a concise weekly executive delta brief.\n"
        "Summarize ONLY the most material NEW developments in 3–5 bullet points in English.\n"
        "STRICT RULES:\n"
        "1. Every bullet citing a news item MUST include its exact tag like [Item 1].\n"
        "2. Do NOT invent numbers, dates, or deal terms not present in the provided items.\n"
        "3. Output markdown bullet points only.\n\n"
        "PRICE ALERTS:\n"
        + ("\n".join(alert_lines) if alert_lines else "None")
        + "\n\nNEW DELTA ITEMS:\n"
        + "\n".join(item_lines)
    )

    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1},
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        cands = data.get("candidates") or []
        parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
        text = "".join(p.get("text", "") for p in parts).strip()
        if not text:
            raise RuntimeError("Empty Gemini response")
        passed, _, invalid = verify_item_citations(text, valid_ids)
        if not passed:
            fallback = build_deterministic_summary(diff_result)
            fb_ok, _, _ = verify_item_citations(fallback, valid_ids)
            return (
                fallback,
                "PASS" if fb_ok else "FAIL",
                f"deterministic-fallback (citation gate blocked invalid IDs: {sorted(invalid)})",
            )
        return text, "PASS", f"gemini-api ({model})"
    except Exception:
        fallback = build_deterministic_summary(diff_result)
        fb_ok, _, _ = verify_item_citations(fallback, valid_ids)
        return fallback, "PASS" if fb_ok else "FAIL", "deterministic-fallback (API error)"


def _fmt_pct(val: Optional[float]) -> str:
    if val is None:
        return "—"
    return f"{val:+.2f}%"


def render_markdown_report(
    diff_result: Dict[str, Any],
    summary_md: str,
    citation_status: str,
    engine_label: str,
) -> str:
    """Render an executive Markdown digest (also rendered natively in GitHub Step Summary)."""
    lines: List[str] = [
        "# Weekly M&A & Market Intelligence Delta Brief",
        "",
        f"**Run:** {diff_result['run_utc']} | "
        f"**Previous Snapshot:** {diff_result['prev_run_utc'] or 'Initial baseline'} | "
        f"**Engine:** `{engine_label}` | "
        f"**Citation Gate:** `{citation_status}`",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Watchlist Targets | {diff_result['targets_count']} |",
        f"| New Signals Surfaced | **{len(diff_result['new_items'])}** |",
        f"| Suppressed Duplicate Articles | {diff_result['suppressed_seen_count']} |",
        f"| Material Alerts (M&A / ≥{diff_result['alert_move_pct']:.1f}% Move) | **{len(diff_result['alerts'])}** |",
        "",
        "## Executive Takeaways",
        summary_md,
        "",
        "## Market Price Delta",
        "| Company | Ticker | Price | Since Last Run | 5-Day Move | Status |",
        "|---|---|---:|---:|---:|---|",
    ]
    for r in diff_result["market_rows"]:
        p_txt = f"{r['price']:.2f} {r['currency']}".strip() if r.get("price") is not None else "N/A"
        status = "ALERT" if r.get("is_alert") else "OK"
        lines.append(
            f"| {r['name']} | `{r['ticker']}` | {p_txt} | "
            f"{_fmt_pct(r.get('delta_since_last_run_pct'))} | {_fmt_pct(r.get('move_5d_pct'))} | `{status}` |"
        )

    lines.extend(["", "## New Source-Linked Developments"])
    new_items = diff_result.get("new_items") or []
    if not new_items:
        lines.append("_No unseen articles detected compared to the previous snapshot._")
    else:
        for it in new_items:
            trig = f" `{'` `'.join(it['triggers'])}`" if it.get("triggers") else ""
            title_part = f"[{it['title']}]({it['link']})" if it.get("link") else it["title"]
            lines.append(
                f"- **[Item {it['item_id']}] {it['company']}** ({it['source']}): {title_part}{trig}"
            )
    lines.append("")
    return "\n".join(lines)


def _md_bullet_to_html(md_text: str) -> str:
    items_html: List[str] = []
    for raw in (md_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("- ") or line.startswith("* "):
            line = line[2:].strip()
        esc_line = html.escape(line)
        esc_line = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", esc_line)
        esc_line = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", esc_line)
        esc_line = re.sub(
            r"\[Item\s+(\d+)\]",
            r'<span class="cite-pill">Item \1</span>',
            esc_line,
            flags=re.IGNORECASE,
        )
        items_html.append(f"<li>{esc_line}</li>")
    return "<ul>" + "".join(items_html) + "</ul>" if items_html else "<p>No takeaways.</p>"


def render_html_report(
    diff_result: Dict[str, Any],
    summary_md: str,
    citation_status: str,
    engine_label: str,
) -> str:
    """Render a self-contained executive HTML digest with conditional formatting."""
    esc = html.escape
    market_trs: List[str] = []
    for r in diff_result["market_rows"]:
        delta = r.get("delta_since_last_run_pct")
        move5 = r.get("move_5d_pct")
        eff = delta if delta is not None else move5
        if eff is None:
            cls = ""
        elif eff >= diff_result["alert_move_pct"]:
            cls = "cf-strong-pos"
        elif eff > 0:
            cls = "cf-pos"
        elif eff <= -diff_result["alert_move_pct"]:
            cls = "cf-strong-neg"
        elif eff < 0:
            cls = "cf-neg"
        else:
            cls = ""
        p_txt = f"{r['price']:.2f} {r['currency']}".strip() if r.get("price") is not None else "N/A"
        badge = '<span class="pill pill-ALERT">ALERT</span>' if r.get("is_alert") else '<span class="pill pill-PASS">OK</span>'
        market_trs.append(
            "<tr>"
            f"<td><strong>{esc(r['name'])}</strong><div class='sub'>{esc(r['sector'])}</div></td>"
            f"<td><code>{esc(r['ticker'])}</code></td>"
            f"<td class='num'>{esc(p_txt)}</td>"
            f"<td class='num {cls if delta is not None else ''}'>{esc(_fmt_pct(delta))}</td>"
            f"<td class='num {cls if delta is None else ''}'>{esc(_fmt_pct(move5))}</td>"
            f"<td>{badge}</td>"
            "</tr>"
        )

    dev_trs: List[str] = []
    for it in diff_result.get("new_items") or []:
        trig_html = "".join(
            f'<span class="trig-pill">{esc(t)}</span>' for t in it.get("triggers") or []
        )
        link_html = (
            f'<a href="{esc(it["link"])}" target="_blank" rel="noopener">{esc(it["title"])}</a>'
            if it.get("link")
            else esc(it["title"])
        )
        dev_trs.append(
            "<tr>"
            f"<td><span class='cite-pill'>Item {it['item_id']}</span></td>"
            f"<td><strong>{esc(it['company'])}</strong></td>"
            f"<td>{link_html} {trig_html}</td>"
            f"<td>{esc(it['source'])}</td>"
            "</tr>"
        )
    if not dev_trs:
        dev_trs.append(
            '<tr><td colspan="4" style="text-align:center;color:#64748b;padding:18px;">'
            "No unseen articles detected since the previous snapshot.</td></tr>"
        )

    gate_cls = "pill-PASS" if citation_status == "PASS" else "pill-ALERT"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Weekly M&amp;A &amp; Market Intel Delta Brief</title>
  <style>
    :root {{
      --navy:#0F2537; --navy-2:#1D3245; --bg:#F8FAFC; --card:#FFFFFF;
      --surface-container:#F1F5F9; --border:#E2E8F0; --outline:#CBD5E1;
      --text:#0F172A; --muted:#64748B;
      --mono:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
    }}
    * {{ box-sizing:border-box; margin:0; padding:0; }}
    body {{
      font-family:"Inter",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
      background:var(--bg); color:var(--text); line-height:1.5;
      -webkit-font-smoothing:antialiased;
    }}
    header {{
      position:sticky; top:0; z-index:30;
      background:#FFFFFF; color:var(--text); padding:16px 32px;
      display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;
      border-bottom:1px solid var(--border); box-shadow:none;
    }}
    header h1 {{ font-size:18px; font-weight:600; letter-spacing:-0.015em; color:var(--navy); }}
    header p {{ font-size:12.5px; color:var(--muted); margin-top:2px; }}
    .hdr-pill {{
      background:var(--surface-container); border:1px solid var(--border);
      border-radius:6px; padding:5px 12px; font-size:12px; color:var(--navy); font-weight:500;
    }}
    main {{ max-width:1180px; margin:24px auto; padding:0 24px 48px; }}
    .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:14px; margin-bottom:20px; }}
    .kpi {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:16px 18px; box-shadow:none; }}
    .kpi-label {{ font-size:11px; text-transform:uppercase; letter-spacing:0.05em; color:var(--muted); font-weight:600; }}
    .kpi-val {{
      font-size:26px; font-weight:600; letter-spacing:-0.02em; color:var(--navy);
      margin-top:4px; font-variant-numeric:tabular-nums lining-nums;
    }}
    .card {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:18px 20px; margin-bottom:18px; overflow-x:auto; box-shadow:none; }}
    .card h2 {{ font-size:15px; font-weight:600; letter-spacing:-0.01em; color:var(--navy); margin-bottom:12px; }}
    .card ul {{ padding-left:18px; }}
    .card li {{ margin-bottom:7px; font-size:13.5px; }}
    table {{ width:100%; border-collapse:collapse; font-size:13px; }}
    th {{
      text-align:left; padding:10px 10px; border-bottom:1px solid var(--outline);
      background:var(--bg); font-size:11px; font-weight:600; letter-spacing:0.04em;
      text-transform:uppercase; color:var(--muted);
    }}
    td {{ padding:10px 10px; border-bottom:1px solid var(--border); vertical-align:middle; }}
    .sub {{ font-size:11.5px; color:var(--muted); }}
    .num {{ text-align:right; font-variant-numeric:tabular-nums lining-nums; font-weight:600; }}
    code {{ font-family:var(--mono); font-size:12px; background:var(--surface-container); color:var(--navy); padding:2px 6px; border-radius:4px; }}
    .cf-pos {{ background:#ECFDF5; color:#065F46; }}
    .cf-strong-pos {{ background:#ECFDF5; color:#065F46; font-weight:700; }}
    .cf-neg {{ background:#FEF2F2; color:#991B1B; }}
    .cf-strong-neg {{ background:#FEF2F2; color:#991B1B; font-weight:700; }}
    .pill {{ display:inline-block; padding:2px 9px; border-radius:999px; font-size:11px; font-weight:600; }}
    .pill-PASS {{ background:#ECFDF5; color:#065F46; }}
    .pill-ALERT {{ background:#FEF2F2; color:#991B1B; }}
    .cite-pill {{
      display:inline-block; background:#E8F2FF; color:#0F2537;
      font-family:var(--mono); font-size:11px; font-weight:500;
      padding:1px 7px; border-radius:4px; white-space:nowrap;
    }}
    .trig-pill {{
      display:inline-block; background:#FFFBEB; color:#92400E; border:1px solid #FDE68A;
      font-size:10.5px; font-weight:600; padding:1px 6px; border-radius:4px;
      margin-left:6px; text-transform:uppercase;
    }}
    a {{ color:#0F2537; text-decoration:underline; text-decoration-color:#CBD5E1; font-weight:500; }}
    a:hover {{ text-decoration-color:#0F2537; }}
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Weekly M&amp;A &amp; Market Intelligence Delta Brief</h1>
      <p>Run: {esc(diff_result['run_utc'])} &bull; Previous Snapshot: {esc(diff_result['prev_run_utc'] or 'Initial baseline')} &bull; Engine: {esc(engine_label)}</p>
    </div>
    <div class="hdr-pill">Citation Gate: <span class="pill {gate_cls}">{esc(citation_status)}</span></div>
  </header>
  <main>
    <div class="kpis">
      <div class="kpi"><div class="kpi-label">Watchlist Targets</div><div class="kpi-val">{diff_result['targets_count']}</div></div>
      <div class="kpi"><div class="kpi-label">New Delta Signals</div><div class="kpi-val">{len(diff_result['new_items'])}</div></div>
      <div class="kpi"><div class="kpi-label">Duplicates Suppressed</div><div class="kpi-val">{diff_result['suppressed_seen_count']}</div></div>
      <div class="kpi"><div class="kpi-label">Material Alerts</div><div class="kpi-val">{len(diff_result['alerts'])}</div></div>
    </div>
    <div class="card">
      <h2>Executive Takeaways</h2>
      {_md_bullet_to_html(summary_md)}
    </div>
    <div class="card">
      <h2>Market Price Delta (Conditional Formatting: &ge; {diff_result['alert_move_pct']:.1f}% Alert Threshold)</h2>
      <table>
        <thead><tr><th>Company</th><th>Ticker</th><th class="num">Price</th><th class="num">Since Last Run</th><th class="num">5-Day Move</th><th>Status</th></tr></thead>
        <tbody>{"".join(market_trs)}</tbody>
      </table>
    </div>
    <div class="card">
      <h2>New Source-Linked Developments</h2>
      <table>
        <thead><tr><th>Ref</th><th>Company</th><th>Headline &amp; Triggers</th><th>Source</th></tr></thead>
        <tbody>{"".join(dev_trs)}</tbody>
      </table>
    </div>
  </main>
</body>
</html>
"""


def build_demo_inputs() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Build a synthetic Run #2 scenario demonstrating deduplication + M&A trigger + price alert."""
    old_hex_title = "Hexagon AB reports steady Q3 organic growth - Reuters"
    old_sand_title = "Sandvik expands mining automation order in Australia - Bloomberg"

    prev_state = {
        "last_run_utc": "2026-12-13 06:00 UTC",
        "prices": {
            "HEXA-B.ST": 108.50,
            "SAND.ST": 221.00,
            "VIT-B.ST": 512.00,
        },
        "seen_articles": [
            article_fingerprint(old_hex_title),
            article_fingerprint(old_sand_title),
        ],
    }

    raw_obs = [
        {
            "name": "Hexagon AB",
            "ticker": "HEXA-B.ST",
            "sector": "Precision Measurement & Autonomy",
            "market": {"price": 114.36, "currency": "SEK", "move_5d_pct": 5.40, "high_1m": 115.0, "low_1m": 106.2},
            "articles": [
                {"title": old_hex_title, "link": "https://example.com/old-hex", "source": "Reuters"},
                {
                    "title": "Hexagon AB announces acquisition of Nordic 3D reality capture software startup - Financial Times",
                    "link": "https://example.com/hex-ma",
                    "source": "Financial Times",
                },
            ],
        },
        {
            "name": "Sandvik AB",
            "ticker": "SAND.ST",
            "sector": "Industrial Engineering & Mining Tech",
            "market": {"price": 224.20, "currency": "SEK", "move_5d_pct": 1.45, "high_1m": 226.4, "low_1m": 216.0},
            "articles": [
                {"title": old_sand_title, "link": "https://example.com/old-sand", "source": "Bloomberg"},
                {
                    "title": "Sandvik updates full-year margin guidance following stronger aftermarket demand - Dagens Industri",
                    "link": "https://example.com/sand-guidance",
                    "source": "Dagens Industri",
                },
            ],
        },
        {
            "name": "Vitec Software Group",
            "ticker": "VIT-B.ST",
            "sector": "Vertical Software Serial Acquirer",
            "market": {"price": 506.00, "currency": "SEK", "move_5d_pct": -1.17, "high_1m": 520.0, "low_1m": 501.0},
            "articles": [
                {
                    "title": "Vitec Software Group completes bolt-on förvärv in vertical healthcare SaaS - Breakit",
                    "link": "https://example.com/vitec-ma",
                    "source": "Breakit",
                },
            ],
        },
    ]
    return raw_obs, prev_state


def main() -> None:
    base_dir = Path(__file__).resolve().parent
    load_dotenv(base_dir / ".env")

    parser = argparse.ArgumentParser(
        description="Stateful weekly M&A & market intelligence delta bot (GitHub Actions ready)."
    )
    parser.add_argument("--watchlist", type=Path, default=base_dir / "watchlist.json")
    parser.add_argument("--state", type=Path, default=base_dir / "state" / "seen_snapshot.json")
    parser.add_argument("--output-dir", type=Path, default=base_dir / "reports")
    parser.add_argument("--update-state", action="store_true", help="Persist updated snapshot JSON")
    parser.add_argument("--demo", action="store_true", help="Run offline simulated delta (no network)")
    parser.add_argument("--filter", dest="target_filter", default="", help="Optional name/ticker filter")
    args = parser.parse_args()

    config = json.loads(args.watchlist.read_text(encoding="utf-8"))
    if args.demo:
        raw_observations, prev_state = build_demo_inputs()
    else:
        targets = config.get("targets") or []
        flt = (args.target_filter or "").strip().lower()
        if flt:
            targets = [
                t for t in targets
                if flt in str(t.get("name", "")).lower() or flt in str(t.get("ticker", "")).lower()
            ]
        prev_state = (
            json.loads(args.state.read_text(encoding="utf-8"))
            if args.state.exists()
            else {"last_run_utc": None, "prices": {}, "seen_articles": []}
        )
        raw_observations = collect_live_observations(targets)

    diff_result = compute_weekly_diff(raw_observations, prev_state, config)
    summary_md, citation_status, engine_label = synthesize_executive_summary(diff_result)
    md_report = render_markdown_report(diff_result, summary_md, citation_status, engine_label)
    html_report = render_html_report(diff_result, summary_md, citation_status, engine_label)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    md_path = args.output_dir / "latest_weekly_brief.md"
    html_path = args.output_dir / "latest_weekly_brief.html"
    md_path.write_text(md_report, encoding="utf-8")
    html_path.write_text(html_report, encoding="utf-8")

    if args.update_state and not args.demo:
        args.state.parent.mkdir(parents=True, exist_ok=True)
        args.state.write_text(
            json.dumps(diff_result["next_state"], indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        with open(gh_summary, "a", encoding="utf-8") as fh:
            fh.write(md_report + "\n")

    print(
        f"Weekly Intel Bot complete | targets={diff_result['targets_count']} | "
        f"new_signals={len(diff_result['new_items'])} | "
        f"suppressed_duplicates={diff_result['suppressed_seen_count']} | "
        f"alerts={len(diff_result['alerts'])} | "
        f"citation_gate={citation_status} | engine={engine_label}"
    )
    print(f" - Markdown: {md_path}")
    print(f" - HTML:     {html_path}")
    if args.update_state and not args.demo:
        print(f" - State:    {args.state} (updated)")


if __name__ == "__main__":
    main()
