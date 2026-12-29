#!/usr/bin/env python3
"""
meme_watcher.py (GitHub Actions Standalone v1.0)
Tự động canh giá (+/-10%), Volume nổ và động thái Ví Cá Solana báo về Telegram 24/7.
Đọc TG_TOKEN và TG_CHAT_ID từ biến môi trường (GitHub Secrets) — KHÔNG chứa bí mật trong code.
"""
import argparse
import html
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
WATCH_CFG_FILE = os.path.join(HERE, "meme_watch_config.json")
STATE_FILE = os.path.join(HERE, "meme_watch_state.json")
SOL_RPC = "https://api.mainnet-beta.solana.com"
UA = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}


def send_telegram(text):
    token = (os.environ.get("TG_TOKEN") or "").strip()
    chat = (os.environ.get("TG_CHAT_ID") or "").strip()
    if not token or not chat:
        print("  (bỏ qua Telegram: thiếu biến môi trường TG_TOKEN hoặc TG_CHAT_ID)")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat,
        "text": text,
        "disable_web_page_preview": "true",
        "parse_mode": "HTML",
    }
    data = urllib.parse.urlencode(payload).encode("utf-8")
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15):
        return True


def load_watch_cfg(path=WATCH_CFG_FILE):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_state(path=STATE_FILE):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    return {"coins": {}, "wallets": {}}


def save_state(state, path=STATE_FILE):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def fetch_dex_batch(cas):
    if not cas:
        return {}
    url = "https://api.dexscreener.com/latest/dex/tokens/" + ",".join(cas)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        ds = json.loads(r.read().decode("utf-8"))
    best = {}
    for p in (ds.get("pairs") or []):
        addr = (p.get("baseToken") or {}).get("address")
        if not addr:
            continue
        lq = float((p.get("liquidity") or {}).get("usd") or 0)
        if addr not in best or lq > best[addr]["liq"]:
            best[addr] = {
                "price": float(p.get("priceUsd") or 0),
                "mc": float(p.get("marketCap") or 0),
                "liq": lq,
                "vol24": float((p.get("volume") or {}).get("h24") or 0),
                "chg1h": float((p.get("priceChange") or {}).get("h1") or 0),
                "chg24h": float((p.get("priceChange") or {}).get("h24") or 0),
            }
    return best


def fetch_wallet_token_balance(wallet, mint):
    time.sleep(0.6)
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "getTokenAccountsByOwner",
        "params": [wallet, {"mint": mint}, {"encoding": "jsonParsed"}],
    }).encode("utf-8")
    req = urllib.request.Request(SOL_RPC, data=body, headers={"Content-Type": "application/json", **UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        res = json.loads(r.read().decode("utf-8")).get("result") or {}
    val = res.get("value") or []
    return sum(float(t["account"]["data"]["parsed"]["info"]["tokenAmount"]["uiAmount"] or 0) for t in val)


def fmt_usd(v):
    if v >= 1_000_000:
        return f"${v/1_000_000:.2f}M"
    if v >= 1_000:
        return f"${v/1_000:.1f}K"
    return f"${v:.0f}"


def evaluate_snapshot(wcfg, state, dex_data, wallet_bals, now_ts=None):
    now_ts = time.time() if now_ts is None else now_ts
    pct_th = float(wcfg.get("price_alert_pct", 10.0))
    default_vol_th = float(wcfg.get("vol24_alert_usd", 50000))
    min_delta = float(wcfg.get("min_wallet_delta_tokens", 300000))

    alerts = []
    c_state = state.setdefault("coins", {})
    w_state = state.setdefault("wallets", {})

    for coin in (wcfg.get("coins") or []):
        name = coin["name"]
        ca = coin["ca"]
        supply = float(coin.get("supply") or 1_000_000_000)
        vol_th = float(coin.get("vol24_alert_usd", default_vol_th))
        d = dex_data.get(ca)
        if not d or d["price"] <= 0:
            continue

        prev = c_state.get(ca)
        if not prev:
            c_state[ca] = {"ref_price": d["price"], "ref_mc": d["mc"], "vol_alert_ts": 0}
        else:
            ref_p = float(prev.get("ref_price") or d["price"])
            if ref_p > 0:
                chg_pct = (d["price"] / ref_p - 1.0) * 100.0
                if abs(chg_pct) >= pct_th:
                    icon = "🟢" if chg_pct > 0 else "🔴"
                    verb = "TĂNG MẠNH" if chg_pct > 0 else "GIẢM MẠNH"
                    alerts.append(
                        f"{icon} <b><code>{html.escape(name)}</code> {verb} {chg_pct:+.1f}%</b>\n"
                        f"MC: <b>{fmt_usd(prev.get('ref_mc', 0))} → {fmt_usd(d['mc'])}</b>\n"
                        f"Giá: <code>${d['price']:.7g}</code>\n"
                        f"Vol 24h: <b>{fmt_usd(d['vol24'])}</b> | LP: {fmt_usd(d['liq'])}"
                    )
                    prev["ref_price"] = d["price"]
                    prev["ref_mc"] = d["mc"]

            last_vol_ts = float(prev.get("vol_alert_ts") or 0)
            if d["vol24"] >= vol_th and (last_vol_ts == 0 or (now_ts - last_vol_ts) >= 6 * 3600):
                alerts.append(
                    f"🔥 <b><code>{html.escape(name)}</code> NỔ VOLUME THẬT!</b>\n"
                    f"Vol 24h: <b>{fmt_usd(d['vol24'])}</b> (vượt mốc {fmt_usd(vol_th)})\n"
                    f"MC: <b>{fmt_usd(d['mc'])}</b> ({d['chg24h']:+.1f}% / 24h)"
                )
                prev["vol_alert_ts"] = now_ts

        for wl in (coin.get("wallets") or []):
            addr = wl["address"]
            label = wl.get("label") or addr[:8]
            key = f"{ca}:{addr}"
            if key not in wallet_bals or wallet_bals[key] is None:
                continue
            cur_amt = float(wallet_bals[key])
            if key not in w_state:
                w_state[key] = cur_amt
                continue
            old_amt = float(w_state[key])
            diff = cur_amt - old_amt
            if abs(diff) >= min_delta:
                icon = "🐋🟢" if diff > 0 else "🐋🔴"
                act = "MUA THÊM" if diff > 0 else "BÁN RA"
                usd_est = abs(diff) * d["price"]
                pct_sup = (cur_amt / supply) * 100.0
                alerts.append(
                    f"{icon} <b>VÍ CÁ {act} <code>{html.escape(name)}</code></b>\n"
                    f"Ví: <b>{html.escape(label)}</b> (<code>{addr[:6]}..{addr[-4:]}</code>)\n"
                    f"Khối lượng: <b>{diff:+,.0f}</b> (~{fmt_usd(usd_est)})\n"
                    f"Còn giữ: <b>{cur_amt:,.0f}</b> ({pct_sup:.2f}% cung) | MC: {fmt_usd(d['mc'])}"
                )
                w_state[key] = cur_amt

    return alerts


def run_once(notify=False):
    wcfg = load_watch_cfg()
    state = load_state()
    coins = wcfg.get("coins") or []
    dex_data = fetch_dex_batch([c["ca"] for c in coins])

    wallet_bals = {}
    for coin in coins:
        for wl in (coin.get("wallets") or []):
            key = f"{coin['ca']}:{wl['address']}"
            try:
                wallet_bals[key] = fetch_wallet_token_balance(wl["address"], coin["ca"])
            except Exception as e:
                print(f"  (lỗi RPC ví {wl['address'][:8]}: {str(e)[:50]})")

    for coin in coins:
        d = dex_data.get(coin["ca"])
        if d:
            print(f"{coin['name']:<10} MC={fmt_usd(d['mc']):>8}  Price=${d['price']:.7g}  Vol24h={fmt_usd(d['vol24']):>8}  LP={fmt_usd(d['liq']):>8}")

    before = json.dumps(state, sort_keys=True)
    alerts = evaluate_snapshot(wcfg, state, dex_data, wallet_bals)
    after = json.dumps(state, sort_keys=True)

    if before != after:
        save_state(state)
        print("-> Đã cập nhật meme_watch_state.json")

    if alerts:
        print(f"-> Phát hiện {len(alerts)} cảnh báo!")
        for msg in alerts:
            if notify:
                send_telegram(msg)
    else:
        print("-> Chưa có biến động >= 10%, nổ Volume hay cá xả/gom mới.")


def _selftest():
    wcfg = {
        "price_alert_pct": 10.0,
        "vol24_alert_usd": 50000,
        "min_wallet_delta_tokens": 300000,
        "coins": [{
            "name": "TEST", "ca": "CA1", "supply": 1000000000, "vol24_alert_usd": 50000,
            "wallets": [{"label": "Whale1", "address": "W1"}],
        }],
    }
    st = {"coins": {}, "wallets": {}}
    assert evaluate_snapshot(wcfg, st, {"CA1": {"price": 0.001, "mc": 100000, "liq": 30000, "vol24": 5000, "chg1h": 0, "chg24h": 0}}, {"CA1:W1": 10000000}, now_ts=1000) == []
    a2 = evaluate_snapshot(wcfg, st, {"CA1": {"price": 0.00112, "mc": 112000, "liq": 32000, "vol24": 60000, "chg1h": 12, "chg24h": 12}}, {"CA1:W1": 8000000}, now_ts=2000)
    assert len(a2) == 3, a2
    assert evaluate_snapshot(wcfg, st, {"CA1": {"price": 0.00112, "mc": 112000, "liq": 32000, "vol24": 60000, "chg1h": 0, "chg24h": 12}}, {"CA1:W1": 8000000}, now_ts=2300) == []
    print("SELFTEST OK")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        _selftest()
        return
    print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}] Bắt đầu quét Meme Watcher...")
    run_once(notify=a.notify)


if __name__ == "__main__":
    main()
