"""OKX 알트코인 선물 듀얼 스캐너 v2 (5m/15m 마감 · 타이트 손절 0.8~2.0% · 지정가 리테스트/50% 되돌림 · 양방향 · 디스코드 알림).

ALGO_SPEC.md v2 규칙 구현 (표준 라이브러리 전용, 외부 패키지 불필요).
사용 예:
    python tools/scan_dual.py                         # 1회 스캔 (기본 5분봉)
    python tools/scan_dual.py --watch                 # 5분마다 상시 스캔 + 신호 시 디스코드 알림
    python tools/scan_dual.py --watch --notify-watch  # 관심 대기(임박) 종목도 함께 알림
    python tools/scan_dual.py --test-discord          # 디스코드 웹훅 연결 테스트
"""
from __future__ import annotations

import argparse
import io
import json
import os
import statistics
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE = "https://www.okx.com"
EXCLUDE_PREFIXES = {
    "USDC", "USDT", "USD", "USDE", "DAI", "FDUSD",
    "XAU", "XAG", "XPT", "XPD", "XCU",
    "QQQ", "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL",
    "US100", "US500", "SPY", "TQQQ", "SQQQ", "SOXL", "SOXS", "TSLL", "AMDL",
    "AMD", "ARM", "ASML", "TSM", "AVGO", "NFLX", "COIN", "MSTR", "PLTR",
    "USO", "UVXY", "XLE", "XLF", "XLV", "XBI",
}

MIN_SL_PCT = 0.8
MAX_SL_PCT = 2.0


def load_alert_env() -> Tuple[str, str, str, str, str]:
    """Read Discord webhook/bot env (and optional Telegram env) from environment or .env file."""
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    discord_bot_token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    discord_channel_id = os.environ.get("DISCORD_CHANNEL_ID", "").strip()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    for env_path in (Path(".env"), Path(__file__).resolve().parent.parent / ".env"):
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k == "DISCORD_WEBHOOK_URL" and not discord_url:
                    discord_url = v
                elif k == "DISCORD_BOT_TOKEN" and not discord_bot_token:
                    discord_bot_token = v
                elif k == "DISCORD_CHANNEL_ID" and not discord_channel_id:
                    discord_channel_id = v
                elif k == "TELEGRAM_BOT_TOKEN" and not token:
                    token = v
                elif k == "TELEGRAM_CHAT_ID" and not chat_id:
                    chat_id = v
    return discord_url, discord_bot_token, discord_channel_id, token, chat_id


OFF_CMDS = {"!off", "/off", "off", "꺼", "끄기", "중지", "정지"}
ON_CMDS = {"!on", "/on", "on", "켜", "켜기", "시작", "재개"}
ACK_OFF_TAG = "⏸️ **[OKX 스캐너] 일시정지 완료**"
ACK_ON_TAG = "▶️ **[OKX 스캐너] 스캔 재개 완료**"


def check_discord_toggle(bot_token: str, channel_id: str, webhook_url: str = "") -> bool:
    """Check latest human message in Discord channel for ON/OFF toggle command.

    Sends a one-time confirmation message via webhook when transitioning to OFF or ON.
    Returns True (enabled) if bot_token/channel_id is not configured or no OFF command is active.
    """
    if not bot_token or not channel_id:
        return True
    req = urllib.request.Request(
        f"https://discord.com/api/v10/channels/{channel_id}/messages?limit=20",
        headers={
            "Authorization": f"Bot {bot_token}",
            "User-Agent": "OKX-Dual-Scanner/2.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            msgs = json.loads(resp.read().decode("utf-8"))
        seen_off_ack = False
        seen_on_ack = False
        for m in msgs:
            content = str(m.get("content") or "").strip()
            author = m.get("author") or {}
            if author.get("bot") or m.get("webhook_id"):
                if ACK_OFF_TAG in content:
                    seen_off_ack = True
                elif ACK_ON_TAG in content:
                    seen_on_ack = True
                continue
            first = content.lower().split()[0] if content else ""
            if first in OFF_CMDS:
                if webhook_url and not seen_off_ack:
                    send_discord(webhook_url, content=f"{ACK_OFF_TAG} (다시 켜려면 `켜` 또는 `!on` 입력)")
                return False
            if first in ON_CMDS:
                if webhook_url and not seen_on_ack:
                    send_discord(webhook_url, content=f"{ACK_ON_TAG} (5분봉 감시 재시작)")
                return True
    except Exception:  # noqa: BLE001
        return True
    return True


def send_discord(
    webhook_url: str,
    content: str = "",
    embed: Optional[Dict[str, Any]] = None,
    image_bytes: Optional[bytes] = None,
    image_name: str = "chart.png",
) -> bool:
    if not webhook_url:
        return False
    payload: Dict[str, Any] = {}
    if content:
        payload["content"] = content
    if embed:
        if image_bytes:
            embed = dict(embed)
            embed["image"] = {"url": f"attachment://{image_name}"}
        payload["embeds"] = [embed]

    if image_bytes:
        boundary = f"----OKXScanner{uuid.uuid4().hex}"
        parts: List[bytes] = []
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="payload_json"\r\n'
                f"Content-Type: application/json\r\n\r\n"
                f"{json.dumps(payload, ensure_ascii=False)}\r\n"
            ).encode("utf-8")
        )
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="files[0]"; filename="{image_name}"\r\n'
                f"Content-Type: image/png\r\n\r\n"
            ).encode("utf-8")
            + image_bytes
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "OKX-Dual-Scanner/2.0",
        }
    else:
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": "OKX-Dual-Scanner/2.0"}

    req = urllib.request.Request(webhook_url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001
        return False


def render_chart_png(kind: str, r: dict, candles: List[Dict[str, Any]], exec_bar: str) -> Optional[bytes]:
    """Render a dark-theme candlestick PNG with Entry + Short/Mid/Long SL & TP lines overlaid."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
    except Exception:  # noqa: BLE001
        return None

    if not candles:
        return None
    bars = candles[-60:]
    entry = float(r.get("entry") or r.get("watch_lv") or r["px"])
    side = r["side"]
    s_mult = 1.0 if side == "LONG" else -1.0
    sl_s = entry * (1.0 - s_mult * 0.009)
    sl_m = entry * (1.0 - s_mult * 0.015)
    sl_l = entry * (1.0 - s_mult * 0.020)
    r_mid = abs(entry - sl_m)
    tp_s = entry + s_mult * r_mid * 1.2
    tp_m = entry + s_mult * r_mid * 2.0
    tp_l = entry + s_mult * r_mid * 3.5

    levels = [
        (entry, f"ENTRY {fmt_px(entry)}", "#38bdf8", "-", 2.0),
        (sl_s,  f"SL1(0.9%) {fmt_px(sl_s)}", "#fb923c", "--", 1.1),
        (sl_m,  f"SL2(1.5%) {fmt_px(sl_m)}", "#f87171", "--", 1.3),
        (sl_l,  f"SL3(2.0%) {fmt_px(sl_l)}", "#dc2626", ":",  1.2),
        (tp_s,  f"TP1(1.2R) {fmt_px(tp_s)}", "#4ade80", "--", 1.1),
        (tp_m,  f"TP2(2.0R) {fmt_px(tp_m)}", "#10b981", "--", 1.3),
        (tp_l,  f"TP3(3.5R) {fmt_px(tp_l)}", "#14b8a6", ":",  1.2),
    ]

    bg = "#0f172a"
    panel = "#111827"
    fig, ax = plt.subplots(figsize=(10.5, 5.4), dpi=130)
    fig.patch.set_facecolor(bg)
    ax.set_facecolor(panel)

    n = len(bars)
    # Risk / Reward shaded bands (using Mid SL/TP)
    ax.axhspan(min(entry, sl_m), max(entry, sl_m), color="#ef4444", alpha=0.09, zorder=0)
    ax.axhspan(min(entry, tp_m), max(entry, tp_m), color="#10b981", alpha=0.09, zorder=0)

    # Candlesticks
    for i, b in enumerate(bars):
        o, h, l, c = b["open"], b["high"], b["low"], b["close"]
        col = "#22c55e" if c >= o else "#ef4444"
        ax.plot([i, i], [l, h], color=col, linewidth=1.0, zorder=2)
        body_lo = min(o, c)
        body_h = max(abs(c - o), (h - l) * 0.05 + 1e-12)
        ax.add_patch(Rectangle((i - 0.32, body_lo), 0.64, body_h, facecolor=col, edgecolor=col, linewidth=0.5, zorder=3))

    all_p = [b["high"] for b in bars] + [b["low"] for b in bars] + [lv[0] for lv in levels]
    pmin, pmax = min(all_p), max(all_p)
    pad = (pmax - pmin) * 0.08 or pmax * 0.005
    ymin, ymax = pmin - pad, pmax + pad
    ax.set_ylim(ymin, ymax)
    ax.set_xlim(-1, n + 14)

    # Overlay level lines + collision-free right-side labels
    sorted_lv = sorted(levels, key=lambda x: x[0])
    min_gap = (ymax - ymin) * 0.052
    label_ys: List[float] = []
    for p, _, _, _, _ in sorted_lv:
        ly = p
        if label_ys and (ly - label_ys[-1]) < min_gap:
            ly = label_ys[-1] + min_gap
        label_ys.append(ly)
    # Pull down if top overflows
    for idx in range(len(label_ys) - 1, -1, -1):
        if label_ys[idx] > ymax - min_gap * 0.4:
            label_ys[idx] = ymax - min_gap * 0.4
        if idx > 0 and (label_ys[idx] - label_ys[idx - 1]) < min_gap:
            label_ys[idx - 1] = label_ys[idx] - min_gap

    for (p, lbl, col, ls, lw), ly in zip(sorted_lv, label_ys):
        ax.plot([-0.5, n - 0.2], [p, p], color=col, linestyle=ls, linewidth=lw, alpha=0.92, zorder=4)
        ax.text(
            n + 0.4, ly, lbl,
            color="#09090b", fontsize=8.0, fontweight="bold", va="center", ha="left",
            bbox=dict(boxstyle="round,pad=0.22", facecolor=col, edgecolor="none"),
            zorder=5,
        )

    # X-axis timestamps
    step = max(1, n // 6)
    ticks = list(range(0, n, step))
    ax.set_xticks(ticks)
    ax.set_xticklabels([bars[t]["dt"][-5:] for t in ticks], color="#94a3b8", fontsize=8.5)
    ax.tick_params(axis="y", colors="#94a3b8", labelsize=8.5)
    ax.grid(color="#334155", alpha=0.35, linestyle="-", linewidth=0.6)
    for sp in ("top", "right"):
        ax.spines[sp].set_visible(False)
    for sp in ("left", "bottom"):
        ax.spines[sp].set_color("#334155")

    ax.set_title(
        f"{r['inst']} ({side} · {exec_bar}) | Px {fmt_px(r['px'])} | Entry {fmt_px(entry)} | 1hRSI {r['rsi_1h']:.1f} | Fund {r['funding_pct']:+.4f}%",
        color="#f8fafc", fontsize=10.5, fontweight="bold", pad=10, loc="left",
    )

    buf = io.BytesIO()
    plt.tight_layout()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    return buf.getvalue()


def build_discord_embed(kind: str, r: dict, exec_bar: str) -> Dict[str, Any]:
    entry = float(r.get("entry") or r.get("watch_lv") or r["px"])
    side = r["side"]
    s_mult = 1.0 if side == "LONG" else -1.0
    sl_s = entry * (1.0 - s_mult * 0.009)
    sl_m = entry * (1.0 - s_mult * 0.015)
    sl_l = entry * (1.0 - s_mult * 0.020)
    r_mid = abs(entry - sl_m)
    tp_s = entry + s_mult * r_mid * 1.2
    tp_m = entry + s_mult * r_mid * 2.0
    tp_l = entry + s_mult * r_mid * 3.5
    color = 0x22C55E if side == "LONG" else 0xEF4444
    valid = "30~60분" if exec_bar == "5m" else "1~2시간"
    return {
        "title": f"{'🟢' if side == 'LONG' else '🔴'} [{kind}] {r['inst']} ({side} · Tier {r['tier']})",
        "color": color,
        "fields": [
            {"name": "현재가", "value": f"`{fmt_px(r['px'])}`", "inline": True},
            {"name": "지정가 진입", "value": f"**`{fmt_px(entry)}`** (유효 {valid})", "inline": True},
            {"name": "지표", "value": f"1hRSI `{r['rsi_1h']:.1f}` | 펀딩 `{r['funding_pct']:+.4f}%`", "inline": True},
            {"name": "단기 (스캘핑)", "value": f"SL `{fmt_px(sl_s)}` (-0.9%)\nTP `{fmt_px(tp_s)}` (1.2R)", "inline": True},
            {"name": "중기 (v2 표준)", "value": f"SL `{fmt_px(sl_m)}` (-1.5%)\nTP `{fmt_px(tp_m)}` (2.0R)", "inline": True},
            {"name": "장기 (스윙)", "value": f"SL `{fmt_px(sl_l)}` (-2.0%)\nTP `{fmt_px(tp_l)}` (3.5R)", "inline": True},
        ],
        "footer": {"text": f"근거: {r.get('tags') or r.get('kind', '')} | {exec_bar} 확정봉"},
    }


def send_telegram(token: str, chat_id: str, text: str) -> bool:
    if not token or not chat_id:
        return False
    body = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok"))
    except Exception:  # noqa: BLE001
        return False


def fmt_px(v: float) -> str:
    if v >= 1000:
        return f"{v:,.1f}"
    if v >= 10:
        return f"{v:.2f}"
    return f"{v:.4f}"


def format_signal_alert(kind: str, r: dict, exec_bar: str) -> str:
    entry = float(r.get("entry") or r.get("watch_lv") or r["px"])
    side = r["side"]
    s_mult = 1.0 if side == "LONG" else -1.0
    sl_s = entry * (1.0 - s_mult * 0.009)
    sl_m = entry * (1.0 - s_mult * 0.015)
    sl_l = entry * (1.0 - s_mult * 0.020)
    r_mid = abs(entry - sl_m)
    tp_s = entry + s_mult * r_mid * 1.2
    tp_m = entry + s_mult * r_mid * 2.0
    tp_l = entry + s_mult * r_mid * 3.5
    emoji = "🟢" if side == "LONG" else "🔴"
    valid = "30~60분" if exec_bar == "5m" else "1~2시간"
    return (
        f"{emoji} [{kind}] {r['inst']} ({side} · Tier {r['tier']})\n"
        f"현재가: {fmt_px(r['px'])} | 지정가 진입: {fmt_px(entry)} (유효 {valid})\n"
        f"• 단기 SL: {fmt_px(sl_s)} (-0.9%) / TP: {fmt_px(tp_s)} (1.2R)\n"
        f"• 중기 SL: {fmt_px(sl_m)} (-1.5%) / TP: {fmt_px(tp_m)} (2.0R)\n"
        f"• 장기 SL: {fmt_px(sl_l)} (-2.0%) / TP: {fmt_px(tp_l)} (3.5R)\n"
        f"근거: {r.get('tags') or r.get('kind', '')} | 1hRSI={r['rsi_1h']:.1f} | 펀딩={r['funding_pct']:+.4f}%"
    )


def okx_get(path: str) -> List[Dict[str, Any]]:
    for attempt in range(4):
        try:
            req = urllib.request.Request(BASE + path, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if str(payload.get("code")) == "0":
                return payload.get("data", [])
            time.sleep(0.4 * (attempt + 1))
        except Exception:  # noqa: BLE001
            time.sleep(0.4 * (attempt + 1))
    return []


def fetch_candles(inst_id: str, bar: str, limit: int) -> List[Dict[str, Any]]:
    rows_raw = okx_get(f"/api/v5/market/candles?instId={inst_id}&bar={bar}&limit={limit}")
    rows = []
    for r in rows_raw:
        confirm = int(r[8]) if len(r) > 8 else 1
        if confirm != 1:
            continue
        ts = int(r[0])
        qvol = float(r[7]) if len(r) > 7 and float(r[7]) > 0 else float(r[5]) * float(r[4])
        rows.append(
            {
                "ts": ts,
                "dt": datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "vol": float(r[5]),
                "quote_vol": qvol,
            }
        )
    rows.sort(key=lambda x: x["ts"])
    return rows


def calc_ema(vals: List[float], period: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(vals)
    if len(vals) < period:
        return out
    k = 2.0 / (period + 1)
    out[period - 1] = sum(vals[:period]) / period
    for i in range(period, len(vals)):
        out[i] = vals[i] * k + out[i - 1] * (1.0 - k)  # type: ignore[operator]
    return out


def calc_rsi(closes: List[float], period: int = 14) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, period + 1)]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, period + 1)]
    ag, al = sum(gains) / period, sum(losses) / period
    out[period] = 100.0 if al == 0 else 100.0 - (100.0 / (1.0 + ag / al))
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (period - 1) + max(d, 0.0)) / period
        al = (al * (period - 1) + max(-d, 0.0)) / period
        out[i] = 100.0 if al == 0 else 100.0 - (100.0 / (1.0 + ag / al))
    return out


def calc_atr(rows: List[Dict[str, Any]], period: int = 14) -> List[Optional[float]]:
    trs = []
    for i, r in enumerate(rows):
        if i == 0:
            trs.append(r["high"] - r["low"])
        else:
            pc = rows[i - 1]["close"]
            trs.append(max(r["high"] - r["low"], abs(r["high"] - pc), abs(r["low"] - pc)))
    out: List[Optional[float]] = [None] * len(rows)
    if len(rows) < period:
        return out
    out[period - 1] = sum(trs[:period]) / period
    for i in range(period, len(rows)):
        out[i] = (out[i - 1] * (period - 1) + trs[i]) / period  # type: ignore[operator]
    return out


def calc_vpvr_quote(rows: List[Dict[str, Any]], window: int = 168, num_bins: int = 24) -> Tuple[float, float, float]:
    sl = rows[-window:]
    pmin = min(b["low"] for b in sl)
    pmax = max(b["high"] for b in sl)
    if pmax <= pmin:
        c = sl[-1]["close"]
        return c, c, c
    bsz = (pmax - pmin) / num_bins
    bins = [0.0] * num_bins
    for b in sl:
        lo = max(0, min(num_bins - 1, int((b["low"] - pmin) / bsz)))
        hi = max(0, min(num_bins - 1, int((b["high"] - pmin) / bsz)))
        ve = b["quote_vol"] / (hi - lo + 1)
        for k in range(lo, hi + 1):
            bins[k] += ve
    tv = sum(bins)
    if tv <= 0:
        return sl[-1]["close"], pmax, pmin
    pi = max(range(num_bins), key=lambda k: bins[k])
    poc = pmin + (pi + 0.5) * bsz
    va = bins[pi]
    li = hi = pi
    tgt = tv * 0.70
    while va < tgt and (li > 0 or hi < num_bins - 1):
        nl = bins[li - 1] if li > 0 else -1.0
        nh = bins[hi + 1] if hi < num_bins - 1 else -1.0
        if nh >= nl:
            hi += 1
            va += bins[hi]
        else:
            li -= 1
            va += bins[li]
    return poc, pmin + (hi + 1) * bsz, pmin + li * bsz


def build_universe(max_coins: int = 60) -> List[Dict[str, Any]]:
    tickers = okx_get("/api/v5/market/tickers?instType=SWAP")
    ois = okx_get("/api/v5/public/open-interest?instType=SWAP")
    oi_map = {row["instId"]: float(row.get("oiUsd") or 0.0) for row in ois}

    universe = []
    for t in tickers:
        inst = t["instId"]
        if not inst.endswith("-USDT-SWAP"):
            continue
        base_sym = inst.split("-")[0]
        if base_sym in EXCLUDE_PREFIXES:
            continue
        last = float(t.get("last") or 0.0)
        vol_usd = float(t.get("volCcy24h") or 0.0) * last
        oi_usd = oi_map.get(inst, 0.0)

        if oi_usd >= 3_000_000 and vol_usd >= 10_000_000:
            tier = "A"
        elif oi_usd >= 1_000_000 and vol_usd >= 3_000_000:
            tier = "B"
        else:
            continue
        universe.append({"inst": inst, "tier": tier, "last": last, "vol_usd": vol_usd, "oi_usd": oi_usd})
    universe.sort(key=lambda x: x["vol_usd"], reverse=True)
    return universe[:max_coins]


def analyze_v2(
    item: Dict[str, Any],
    btc_7d_ret: float,
    allow_long: bool,
    allow_short: bool,
    exec_bar: str = "5m",
) -> Tuple[Optional[dict], Optional[dict], Optional[dict]]:
    inst = item["inst"]
    rec_a: Optional[dict] = None
    rec_b: Optional[dict] = None
    rec_watch: Optional[dict] = None
    try:
        c1h = fetch_candles(inst, "1H", 180)
        c15 = fetch_candles(inst, exec_bar, 60)
        fr_rows = okx_get(f"/api/v5/public/funding-rate?instId={inst}")
        funding_pct = (float(fr_rows[0].get("fundingRate") or 0.0) * 100.0) if fr_rows else 0.0
        if len(c1h) < 168 or len(c15) < 40:
            return None, None, None

        closes_1h = [b["close"] for b in c1h]
        rsi_1h = calc_rsi(closes_1h, 14)[-1]
        ema20_1h = calc_ema(closes_1h, 20)[-1]
        ema50_1h = calc_ema(closes_1h, 50)[-1]
        poc, vah, val = calc_vpvr_quote(c1h, window=168, num_bins=24)
        ret_7d = (closes_1h[-1] / closes_1h[-168] - 1.0) * 100.0

        closes_15 = [b["close"] for b in c15]
        rsi_15_arr = calc_rsi(closes_15, 14)
        atr_15_arr = calc_atr(c15, 14)
        r15 = c15[-1]
        rsi_15, prsi_15 = rsi_15_arr[-1], rsi_15_arr[-2]
        atr_15 = atr_15_arr[-1]
        if None in (rsi_1h, ema20_1h, ema50_1h, rsi_15, prsi_15, atr_15) or atr_15 <= 0:
            return None, None, None

        px = r15["close"]
        trend_up = closes_1h[-1] > ema50_1h    # type: ignore[operator]
        trend_dn = closes_1h[-1] < ema50_1h    # type: ignore[operator]
        med_qvol_15 = statistics.median(b["quote_vol"] for b in c15[-24:-4])
        rec_watch: Optional[dict] = None

        # ==============================================================
        # 전략 A: VAH 돌파(LONG) / VAL 이탈(SHORT) 후 리테스트 지정가
        # ==============================================================
        for idx in (-1, -2, -3):
            b = c15[idx]
            pb = c15[idx - 1]
            vm = (b["quote_vol"] / med_qvol_15) if med_qvol_15 > 0 else 0.0
            vol_ok = 1.3 <= vm <= 5.0

            # LONG: 1H EMA50 상승추세 + VAH 돌파 후 리테스트 지정가
            if allow_long and trend_up and b["close"] > vah and pb["close"] <= vah and px >= vah and vol_ok:
                entry = min(vah, (b["high"] + b["low"]) / 2.0)
                if entry > px:
                    entry = vah
                sl = min(b["low"], vah - 0.5 * atr_15)  # type: ignore[operator]
                sl_pct = (entry - sl) / entry * 100.0
                if MIN_SL_PCT <= sl_pct <= MAX_SL_PCT:
                    tp1 = entry + (entry - sl) * 1.5
                    tp2 = entry + (entry - sl) * 3.0
                    rec_a = {
                        "inst": inst, "tier": item["tier"], "side": "LONG",
                        "px": px, "entry": entry, "sl": sl, "sl_pct": sl_pct,
                        "tp1": tp1, "tp2": tp2, "rr": 1.5, "vol_mult": vm,
                        "rsi_1h": rsi_1h, "funding_pct": funding_pct,
                        "tags": f"VAH리테스트,거래량{vm:.1f}x" + (",RS우위" if ret_7d > btc_7d_ret else ""),
                    }
                    break

            # SHORT: 1H EMA50 하락추세 + VAL 이탈 후 리테스트 지정가
            if allow_short and trend_dn and b["close"] < val and pb["close"] >= val and px <= val and vol_ok:
                entry = max(val, (b["high"] + b["low"]) / 2.0)
                if entry < px:
                    entry = val
                sl = max(b["high"], val + 0.5 * atr_15)  # type: ignore[operator]
                sl_pct = (sl - entry) / entry * 100.0
                if MIN_SL_PCT <= sl_pct <= MAX_SL_PCT:
                    tp1 = entry - (sl - entry) * 1.5
                    tp2 = entry - (sl - entry) * 3.0
                    rec_a = {
                        "inst": inst, "tier": item["tier"], "side": "SHORT",
                        "px": px, "entry": entry, "sl": sl, "sl_pct": sl_pct,
                        "tp1": tp1, "tp2": tp2, "rr": 1.5, "vol_mult": vm,
                        "rsi_1h": rsi_1h, "funding_pct": funding_pct,
                        "tags": f"VAL이탈리테스트,거래량{vm:.1f}x" + (",약세RS" if ret_7d < btc_7d_ret else ""),
                    }
                    break

        # ==============================================================
        # 전략 B: 유동성 스윕 후 반전봉 50% 되돌림 지정가 (LONG / SHORT)
        # ==============================================================
        prior_low_6h = min(b["low"] for b in c15[-27:-3])
        prior_high_6h = max(b["high"] for b in c15[-27:-3])
        recent_3 = c15[-3:]
        rec_low = min(b["low"] for b in recent_3)
        rec_high = max(b["high"] for b in recent_3)

        # --- B-LONG: 1H EMA50 상승추세 + 1h RSI<=42 + 하단 스윕 + 복귀 + 양봉 반전 -> 50% 되돌림 지정가 ---
        if allow_long and trend_up and rsi_1h <= 42.0:  # type: ignore[operator]
            swept_l = (rec_low < val and px >= val * 0.998) or (rec_low < prior_low_6h and px > prior_low_6h)
            wick_l = any(
                (b["high"] - b["low"]) > 0 and ((min(b["open"], b["close"]) - b["low"]) / (b["high"] - b["low"])) >= 0.30
                for b in recent_3
            )
            rev_l = (r15["close"] > r15["open"]) and (rsi_15 > prsi_15)  # type: ignore[operator]
            if swept_l and wick_l and rev_l:
                entry = (r15["high"] + r15["low"]) / 2.0
                sl = rec_low * 0.9985
                sl_pct = (entry - sl) / entry * 100.0
                tgts = [x for x in (poc, ema20_1h) if x > entry * 1.006]  # type: ignore[operator]
                tp1 = min(tgts) if tgts else (entry + (entry - sl) * 1.5)
                rr = ((tp1 - entry) / (entry - sl)) if entry > sl else 0.0
                if MIN_SL_PCT <= sl_pct <= MAX_SL_PCT and rr >= 1.5:
                    score = 60
                    tags = ["하단스윕복귀", "50%지정가"]
                    if rsi_1h <= 38.0:  # type: ignore[operator]
                        score += 15
                        tags.append("1h과매도")
                    if funding_pct < 0:
                        score += 15
                        tags.append("음수펀딩")
                    if ret_7d > btc_7d_ret:
                        score += 10
                        tags.append("RS우위")
                    rec_b = {
                        "inst": inst, "tier": item["tier"], "side": "LONG", "score": score,
                        "px": px, "entry": entry, "sl": sl, "sl_pct": sl_pct,
                        "tp1": tp1, "rr": rr, "funding_pct": funding_pct, "rsi_1h": rsi_1h,
                        "tags": ",".join(tags),
                    }

        # --- B-SHORT: 1H EMA50 하락추세 + 1h RSI>=58 + 상단 스윕 + 재진입 + 음봉 반전 -> 50% 되돌림 지정가 ---
        if allow_short and trend_dn and rsi_1h >= 58.0 and rec_b is None:  # type: ignore[operator]
            swept_s = (rec_high > vah and px <= vah * 1.002) or (rec_high > prior_high_6h and px < prior_high_6h)
            wick_s = any(
                (b["high"] - b["low"]) > 0 and ((b["high"] - max(b["open"], b["close"])) / (b["high"] - b["low"])) >= 0.30
                for b in recent_3
            )
            rev_s = (r15["close"] < r15["open"]) and (rsi_15 < prsi_15)  # type: ignore[operator]
            if swept_s and wick_s and rev_s:
                entry = (r15["high"] + r15["low"]) / 2.0
                sl = rec_high * 1.0015
                sl_pct = (sl - entry) / entry * 100.0
                tgts = [x for x in (poc, ema20_1h) if x < entry * 0.994]  # type: ignore[operator]
                tp1 = max(tgts) if tgts else (entry - (sl - entry) * 1.5)
                rr = ((entry - tp1) / (sl - entry)) if sl > entry else 0.0
                if MIN_SL_PCT <= sl_pct <= MAX_SL_PCT and rr >= 1.5:
                    score = 60
                    tags = ["상단스윕거절", "50%지정가"]
                    if rsi_1h >= 62.0:  # type: ignore[operator]
                        score += 15
                        tags.append("1h과매수")
                    if funding_pct > 0.01:
                        score += 15
                        tags.append("양수펀딩과열")
                    if ret_7d < btc_7d_ret:
                        score += 10
                        tags.append("약세RS")
                    rec_b = {
                        "inst": inst, "tier": item["tier"], "side": "SHORT", "score": score,
                        "px": px, "entry": entry, "sl": sl, "sl_pct": sl_pct,
                        "tp1": tp1, "rr": rr, "funding_pct": funding_pct, "rsi_1h": rsi_1h,
                        "tags": ",".join(tags),
                    }
        # ==============================================================
        # 관심 대기 (추세 일치 + 매물대 경계/눌림 근접, 다음 5m 확인 시 진입 후보)
        # ==============================================================
        if rec_a is None and rec_b is None:
            dist_vah = (vah - px) / px * 100.0
            dist_val = (px - val) / px * 100.0
            if allow_long and trend_up:
                if -0.5 <= dist_vah <= 1.2:
                    est_sl = min(r15["low"], vah - 0.5 * atr_15)  # type: ignore[operator]
                    sl_p = (vah - est_sl) / vah * 100.0
                    if MIN_SL_PCT <= sl_p <= MAX_SL_PCT:
                        rec_watch = {
                            "inst": inst, "tier": item["tier"], "side": "LONG", "kind": "VAH돌파임박",
                            "px": px, "watch_lv": vah, "sl": est_sl, "sl_pct": sl_p,
                            "rsi_1h": rsi_1h, "funding_pct": funding_pct, "dist": abs(dist_vah),
                        }
                elif rsi_1h <= 45.0 and dist_val <= 1.5:  # type: ignore[operator]
                    est_sl = rec_low * 0.9985
                    sl_p = (px - est_sl) / px * 100.0
                    if MIN_SL_PCT <= sl_p <= MAX_SL_PCT:
                        rec_watch = {
                            "inst": inst, "tier": item["tier"], "side": "LONG", "kind": "VAL눌림반등대기",
                            "px": px, "watch_lv": val, "sl": est_sl, "sl_pct": sl_p,
                            "rsi_1h": rsi_1h, "funding_pct": funding_pct, "dist": abs(dist_val),
                        }
            elif allow_short and trend_dn:
                if -0.5 <= dist_val <= 1.2:
                    est_sl = max(r15["high"], val + 0.5 * atr_15)  # type: ignore[operator]
                    sl_p = (est_sl - val) / val * 100.0
                    if MIN_SL_PCT <= sl_p <= MAX_SL_PCT:
                        rec_watch = {
                            "inst": inst, "tier": item["tier"], "side": "SHORT", "kind": "VAL이탈임박",
                            "px": px, "watch_lv": val, "sl": est_sl, "sl_pct": sl_p,
                            "rsi_1h": rsi_1h, "funding_pct": funding_pct, "dist": abs(dist_val),
                        }
                elif rsi_1h >= 55.0 and dist_vah <= 1.5:  # type: ignore[operator]
                    est_sl = rec_high * 1.0015
                    sl_p = (est_sl - px) / px * 100.0
                    if MIN_SL_PCT <= sl_p <= MAX_SL_PCT:
                        rec_watch = {
                            "inst": inst, "tier": item["tier"], "side": "SHORT", "kind": "VAH저항숏대기",
                            "px": px, "watch_lv": vah, "sl": est_sl, "sl_pct": sl_p,
                            "rsi_1h": rsi_1h, "funding_pct": funding_pct, "dist": abs(dist_vah),
                        }
    except Exception:  # noqa: BLE001
        pass
    return rec_a, rec_b, rec_watch


def run_scan_once(exec_bar: str) -> Tuple[List[dict], List[dict], List[dict]]:
    btc_4h = fetch_candles("BTC-USDT-SWAP", "4H", 50)
    btc_1h = fetch_candles("BTC-USDT-SWAP", "1H", 170)
    btc_exec = fetch_candles("BTC-USDT-SWAP", exec_bar, 5)
    btc_4h_chg = (btc_4h[-1]["close"] / btc_4h[-1]["open"] - 1.0) * 100.0
    btc_7d_ret = (btc_1h[-1]["close"] / btc_1h[-168]["close"] - 1.0) * 100.0
    allow_long = btc_4h_chg > -3.0
    allow_short = btc_4h_chg < 3.0

    universe = build_universe(max_coins=60)
    bar_dt = btc_exec[-1]["dt"] if btc_exec else btc_1h[-1]["dt"]
    print(f"\n=== OKX 알트코인 선물 듀얼 스캐너 v2 ({bar_dt} UTC | {exec_bar} 확정봉 | 손절 {MIN_SL_PCT}~{MAX_SL_PCT}% | 지정가 전용) ===")
    print(
        f"BTC 국면: ${btc_1h[-1]['close']:,.1f} | 4H={btc_4h_chg:+.2f}% | 7일={btc_7d_ret:+.2f}% | "
        f"허용방향: {'LONG' if allow_long else '-'}/{'SHORT' if allow_short else '-'} | 대상: {len(universe)}종목\n"
    )

    list_a: List[dict] = []
    list_b: List[dict] = []
    list_w: List[dict] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(analyze_v2, item, btc_7d_ret, allow_long, allow_short, exec_bar) for item in universe]
        for f in as_completed(futs):
            ra, rb, rw = f.result()
            if ra:
                list_a.append(ra)
            if rb:
                list_b.append(rb)
            if rw:
                list_w.append(rw)

    valid_a = "30~60분" if exec_bar == "5m" else "2시간"
    valid_b = "30분" if exec_bar == "5m" else "1시간"

    list_a.sort(key=lambda x: x["vol_mult"], reverse=True)
    print(f"[전략 A] 매물대 돌파·이탈 리테스트 지정가 ({exec_bar} 확인 / 유효 {valid_a} / 안 주면 패스)")
    print(f"{'방향':<6} {'종목':<16} {'T':<2} {'현재가':>10} {'지정가진입':>10} {'손절(폭%)':>15} {'1차익절(1.5R)':>13} {'1hRSI':>5} {'근거'}")
    print("-" * 115)
    if not list_a:
        print("  (현재 손절폭 0.8~2.0% 조건을 충족하는 리테스트 셋업 없음)")
    for r in list_a[:10]:
        sl_s = f"{r['sl']:.4g}({r['sl_pct']:.1f}%)"
        print(
            f"{r['side']:<6} {r['inst']:<16} {r['tier']:<2} {r['px']:>10.4g} {r['entry']:>10.4g} "
            f"{sl_s:>15} {r['tp1']:>13.4g} {r['rsi_1h']:>5.1f} {r['tags']}"
        )

    list_b.sort(key=lambda x: (x["score"], x["rr"]), reverse=True)
    print(f"\n[전략 B] 유동성 스윕 후 50% 되돌림 지정가 반전 ({exec_bar} 확인 / 유효 {valid_b} / 안 주면 패스)")
    print(f"{'방향':<6} {'종목':<16} {'T':<2} {'점수':>4} {'현재가':>10} {'지정가진입':>10} {'손절(폭%)':>15} {'1차목표(R:R)':>17} {'펀딩%':>7} {'근거'}")
    print("-" * 125)
    if not list_b:
        print("  (현재 손절폭 0.8~2.0% & R:R>=1.5 조건을 충족하는 스윕 반전 셋업 없음)")
    for r in list_b[:10]:
        sl_s = f"{r['sl']:.4g}({r['sl_pct']:.1f}%)"
        tg_s = f"{r['tp1']:.4g}({r['rr']:.1f}R)"
        print(
            f"{r['side']:<6} {r['inst']:<16} {r['tier']:<2} {r['score']:>4d} {r['px']:>10.4g} {r['entry']:>10.4g} "
            f"{sl_s:>15} {tg_s:>17} {r['funding_pct']:>+7.4f} {r['tags']}"
        )

    list_w.sort(key=lambda x: x["dist"])
    print(f"\n[관심 대기] 1H EMA50 추세 일치 + 매물대 경계 근접 (다음 {exec_bar}봉 확인 시 즉시 지정가 후보)")
    print(f"{'방향':<6} {'종목':<16} {'T':<2} {'유형':<16} {'현재가':>10} {'핵심레벨':>10} {'예상손절(폭%)':>15} {'1hRSI':>5} {'펀딩%':>7}")
    print("-" * 105)
    if not list_w:
        print("  (현재 근접 대기 종목 없음)")
    for r in list_w[:10]:
        sl_s = f"{r['sl']:.4g}({r['sl_pct']:.1f}%)"
        print(
            f"{r['side']:<6} {r['inst']:<16} {r['tier']:<2} {r['kind']:<16} {r['px']:>10.4g} "
            f"{r['watch_lv']:>10.4g} {sl_s:>15} {r['rsi_1h']:>5.1f} {r['funding_pct']:>+7.4f}"
        )

    print(f"\n>>> 요약 | [전략 A 리테스트] {len(list_a)}건 | [전략 B 스윕50%] {len(list_b)}건 | [관심 대기] {len(list_w)}건")
    return list_a, list_b, list_w


def main() -> None:
    parser = argparse.ArgumentParser(description="OKX 알트코인 선물 듀얼 스캐너 v2 (5m/15m 마감 + 디스코드/텔레그램 알림)")
    parser.add_argument("--bar", default="5m", choices=["5m", "15m"], help="실행 확정봉 타임프레임 (기본: 5m)")
    parser.add_argument("--watch", action="store_true", help="상시 자동 스캔 + 신호 발생 시 디스코드 알림 발송")
    parser.add_argument("--once-notify", action="store_true", help="1회 스캔 후 신호 발생 시 디스코드 알림 발송 후 종료 (GitHub Actions용)")
    parser.add_argument("--interval", type=int, default=300, help="--watch 스캔 주기(초, 기본: 300초 = 5분)")
    parser.add_argument("--notify-watch", action="store_true", help="[관심 대기(임박)] 종목도 알림 발송")
    parser.add_argument("--test-discord", action="store_true", help="디스코드 웹훅 알림 연결 테스트 후 종료")
    parser.add_argument("--test-telegram", action="store_true", help="텔레그램 알림 연결 테스트 후 종료")
    args = parser.parse_args()

    discord_url, discord_bot_token, discord_channel_id, token, chat_id = load_alert_env()
    if args.test_discord:
        ok = send_discord(
            discord_url,
            embed={
                "title": "✅ [OKX 듀얼 스캐너 v2] 디스코드 알림 연결 성공!",
                "description": "이제 `python tools/scan_dual.py --watch` 실행 시 5분마다 자동 스캔하며 타점이 나오면 진입가 + 단기/중기/장기 손절·타겟 카드를 보내드립니다.",
                "color": 0x38BDF8,
            },
        )
        print("디스코드 테스트 발송 성공!" if ok else "[오류] .env에 DISCORD_WEBHOOK_URL을 입력해 주세요.")
        return

    if args.test_telegram:
        ok = send_telegram(token, chat_id, "[OKX 듀얼 스캐너 v2] 텔레그램 신호 알림 연결 테스트 성공!")
        print("텔레그램 테스트 발송 성공!" if ok else "[오류] .env에 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID를 확인하세요.")
        return

    if args.once_notify:
        if not check_discord_toggle(discord_bot_token, discord_channel_id, discord_url):
            print("[일시정지] 디스코드 채널에 OFF(꺼/!off) 명령이 활성화되어 있어 스캔을 건너뜁니다. (재개: 켜 또는 !on)")
            return
        list_a, list_b, list_w = run_scan_once(args.bar)
        alerts: List[Tuple[str, dict]] = [("전략A-리테스트", r) for r in list_a] + [("전략B-스윕50%", r) for r in list_b]
        if args.notify_watch:
            alerts += [("관심대기", r) for r in list_w[:5]]
        for kind, r in alerts:
            img = render_chart_png(kind, r, fetch_candles(r["inst"], args.bar, 65), args.bar) if discord_url else None
            if discord_url:
                send_discord(discord_url, embed=build_discord_embed(kind, r, args.bar), image_bytes=img)
            if token and chat_id:
                send_telegram(token, chat_id, format_signal_alert(kind, r, args.bar))
            print(f"  [알림 발송 완료] {kind}:{r['inst']}:{r['side']}")
        return

    if not args.watch:
        run_scan_once(args.bar)
        return

    if not discord_url and not (token and chat_id):
        print("[주의] .env에 DISCORD_WEBHOOK_URL이 없어 콘솔 출력만 진행합니다.")
    else:
        if discord_url:
            send_discord(
                discord_url,
                content=f"🚀 **[OKX 듀얼 스캐너 v2 시작]** `{args.bar}` 확정봉 감시 (`{args.interval}초` 주기 | 손절 0.8~2.0% 지정가)",
            )
        if token and chat_id:
            send_telegram(token, chat_id, f"[OKX 듀얼 스캐너 v2 시작] {args.bar} 확정봉 감시 ({args.interval}초 주기)")

    last_alert: Dict[str, float] = {}
    cooldown_sec = 1800  # 같은 종목·방향 30분 중복 알림 방지
    bar_sec = 300 if args.bar == "5m" else 900

    def _sleep_until_next_boundary() -> None:
        """Sleep until the next 5m/15m candle close + 3s while polling Discord ON/OFF every 10s."""
        now_t = time.time()
        next_boundary = ((int(now_t) // bar_sec) + 1) * bar_sec + 3
        wait_s = max(5, int(next_boundary - now_t))
        target_str = datetime.fromtimestamp(next_boundary).strftime("%H:%M:%S")
        print(f"\n[{datetime.now().strftime('%H:%M:%S')}] 다음 {args.bar} 마감({target_str}, {wait_s}초 후)에 자동 스캔 대기... (종료: Ctrl+C)")
        while time.time() < next_boundary:
            if discord_bot_token and discord_channel_id:
                check_discord_toggle(discord_bot_token, discord_channel_id, discord_url)
            rem = next_boundary - time.time()
            if rem <= 0:
                break
            time.sleep(min(10.0, rem))

    try:
        while True:
            if not check_discord_toggle(discord_bot_token, discord_channel_id, discord_url):
                print(f"[{datetime.now().strftime('%H:%M:%S')}] [일시정지] 디스코드 OFF 상태 -> 10초마다 켜기 명령 감시 중...")
                time.sleep(10)
                continue
            list_a, list_b, list_w = run_scan_once(args.bar)
            now = time.time()
            alerts: List[Tuple[str, dict]] = [("전략A-리테스트", r) for r in list_a] + [("전략B-스윕50%", r) for r in list_b]
            if args.notify_watch:
                alerts += [("관심대기", r) for r in list_w[:5]]

            for kind, r in alerts:
                key = f"{kind}:{r['inst']}:{r['side']}"
                if now - last_alert.get(key, 0.0) >= cooldown_sec:
                    sent = False
                    if discord_url:
                        img = render_chart_png(kind, r, fetch_candles(r["inst"], args.bar, 65), args.bar)
                        sent = send_discord(discord_url, embed=build_discord_embed(kind, r, args.bar), image_bytes=img) or sent
                    if token and chat_id:
                        sent = send_telegram(token, chat_id, format_signal_alert(kind, r, args.bar)) or sent
                    if sent:
                        print(f"  [알림 발송 완료] {key}")
                    last_alert[key] = now

            _sleep_until_next_boundary()
    except KeyboardInterrupt:
        print("\n사용자 요청(Ctrl+C)으로 스캐너를 종료합니다.")


if __name__ == "__main__":
    main()
