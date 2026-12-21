#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "matplotlib>=3.9",
# ]
# ///
"""Analyze Antigravity CLI session token usage from local transcripts."""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sqlite3
import subprocess
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PR_RE = re.compile(r"\b(?:PR|pull request)\s*#?(\d{2,4})\b", re.I)
ISSUE_RE = re.compile(r"\b(?:issue|issues)\s*#?(\d{2,4})\b", re.I)
GH_PR_RE = re.compile(r"/pull/(\d{2,4})\b")
GH_ISS_RE = re.compile(r"/issues/(\d{2,4})\b")
BRANCH_RE = re.compile(r"\b(?:feat|fix|chore|refactor|docs|perf|ci|build)/(\d{2,4})-[\w-]+", re.I)
REVIEW_RE = re.compile(
    r"(/caveman-review|\brevise\s+o\s+pr\b|\brevis[aã]o\s+d[eo]\s+pr\b|\breview\s+(?:this\s+)?pr\b|\brevisar\s+o\s+pr\b)",
    re.I,
)
IGNORED_NUMS = {2024, 2025, 2026, 2027}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Gera resumo e gráficos de consumo de sessões do Antigravity."
    )
    parser.add_argument(
        "--brain-dir",
        default="~/.gemini/antigravity-cli/brain",
        help="Diretório brain do Antigravity (padrão: ~/.gemini/antigravity-cli/brain)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Filtra apenas os últimos N dias (padrão: todo o histórico com tokens)",
    )
    parser.add_argument("--since", type=str, default=None, help="Data inicial (YYYY-MM-DD)")
    parser.add_argument("--until", type=str, default=None, help="Data final (YYYY-MM-DD)")
    parser.add_argument(
        "--tz",
        type=int,
        default=-3,
        help="Offset de fuso horário em horas (padrão: -3 / BRT)",
    )
    parser.add_argument(
        "--out",
        default="antigravity_usage.png",
        help="Caminho do gráfico principal PNG (padrão: antigravity_usage.png)",
    )
    parser.add_argument(
        "--pr-out",
        default=None,
        help="Caminho do gráfico PNG por PR/Issue (padrão: <out>_pr_issues.png quando --by-pr está ativo)",
    )
    parser.add_argument(
        "--no-chart",
        action="store_true",
        help="Imprime apenas o resumo no terminal sem gerar PNGs",
    )
    parser.add_argument(
        "--by-pr",
        action="store_true",
        help="Inclui ranking heurístico por PR e issue (com quebra Implementação vs Revisão) e gera gráfico de PR/Issue",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Repositório GitHub (owner/repo) para buscar títulos de PRs/issues via gh CLI; omita para usar o repo atual",
    )
    parser.add_argument(
        "--no-gh",
        action="store_true",
        help="Não consulta o gh CLI para buscar títulos de PRs e issues",
    )
    return parser.parse_args()


def load_session_titles(brain_dir: str) -> dict[str, str]:
    db_path = Path(os.path.expanduser(brain_dir)).parent / "conversation_summaries.db"
    if not db_path.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        rows = conn.execute("SELECT conversation_id, title FROM conversation_summaries").fetchall()
        conn.close()
        return dict(rows)
    except sqlite3.Error:
        return {}


def fetch_gh_titles(repo: str | None) -> tuple[dict[int, str], dict[int, str]]:
    pr_titles: dict[int, str] = {}
    iss_titles: dict[int, str] = {}
    repo_flags = ["--repo", repo] if repo else []
    try:
        pr_res = subprocess.run(
            ["gh", "pr", "list", "--state", "all", "--limit", "300", "--json", "number,title", *repo_flags],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if pr_res.returncode == 0 and pr_res.stdout.strip():
            pr_titles = {x["number"]: x["title"] for x in json.loads(pr_res.stdout)}

        iss_res = subprocess.run(
            ["gh", "issue", "list", "--state", "all", "--limit", "300", "--json", "number,title", *repo_flags],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if iss_res.returncode == 0 and iss_res.stdout.strip():
            iss_titles = {x["number"]: x["title"] for x in json.loads(iss_res.stdout)}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        pass
    return pr_titles, iss_titles


def load_usage(
    brain_dir: str,
    tz_offset: int,
    since: date | None,
    until: date | None,
    valid_prs: set[int] | None = None,
    valid_issues: set[int] | None = None,
):
    tz = timezone(timedelta(hours=tz_offset))
    pattern = os.path.join(
        os.path.expanduser(brain_dir), "*", ".system_generated", "logs", "transcript.jsonl"
    )
    files = glob.glob(pattern)
    conv_titles = load_session_titles(brain_dir)

    by_day = defaultdict(lambda: {"sessions": set(), "calls": 0, "in": 0, "out": 0, "cache": 0})
    by_hour = defaultdict(lambda: {"sessions": set(), "calls": 0, "in": 0, "out": 0, "cache": 0})
    sessions_meta = []

    all_sessions = set()
    totals = {"in": 0, "out": 0, "cache": 0, "calls": 0}

    for fp in files:
        conv_id = Path(fp).parts[-4]
        s_in = s_out = s_cache = s_calls = 0
        prs: dict[int, int] = defaultdict(int)
        issues: dict[int, int] = defaultdict(int)
        first_user = ""

        try:
            with open(fp, encoding="utf-8") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    inp = d.get("input_tokens") or 0
                    out = d.get("output_tokens") or 0
                    cache = d.get("cache_read_tokens") or 0
                    ts = d.get("created_at")

                    if inp or out or cache:
                        if not ts:
                            continue
                        dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz)
                        day = dt.date()
                        if since and day < since:
                            continue
                        if until and day > until:
                            continue

                        all_sessions.add(conv_id)
                        totals["in"] += inp
                        totals["out"] += out
                        totals["cache"] += cache
                        totals["calls"] += 1

                        by_day[day]["sessions"].add(conv_id)
                        by_day[day]["calls"] += 1
                        by_day[day]["in"] += inp
                        by_day[day]["out"] += out
                        by_day[day]["cache"] += cache

                        hr = dt.hour
                        by_hour[hr]["sessions"].add(conv_id)
                        by_hour[hr]["calls"] += 1
                        by_hour[hr]["in"] += inp
                        by_hour[hr]["out"] += out
                        by_hour[hr]["cache"] += cache

                        s_in += inp
                        s_out += out
                        s_cache += cache
                        s_calls += 1

                    txt = str(d.get("content", ""))
                    if d.get("type") == "USER_INPUT" and not first_user:
                        first_user = txt[:1500]

                    blob = txt
                    if d.get("tool_calls"):
                        blob += " " + json.dumps(d.get("tool_calls"))

                    for m in PR_RE.findall(blob):
                        n = int(m)
                        if n not in IGNORED_NUMS and (valid_prs is None or n in valid_prs):
                            prs[n] += 2
                    for m in GH_PR_RE.findall(blob):
                        n = int(m)
                        if n not in IGNORED_NUMS and (valid_prs is None or n in valid_prs):
                            prs[n] += 3
                    for m in ISSUE_RE.findall(blob):
                        n = int(m)
                        if n not in IGNORED_NUMS and (valid_issues is None or n in valid_issues):
                            issues[n] += 2
                    for m in GH_ISS_RE.findall(blob):
                        n = int(m)
                        if n not in IGNORED_NUMS and (valid_issues is None or n in valid_issues):
                            issues[n] += 3
                    for m in BRANCH_RE.findall(blob):
                        n = int(m)
                        if n not in IGNORED_NUMS and (valid_issues is None or n in valid_issues):
                            issues[n] += 2
        except OSError:
            continue

        if s_calls > 0:
            title = conv_titles.get(conv_id, "")
            for m in PR_RE.findall(title):
                n = int(m)
                if n not in IGNORED_NUMS and (valid_prs is None or n in valid_prs):
                    prs[n] += 5
            for m in ISSUE_RE.findall(title):
                n = int(m)
                if n not in IGNORED_NUMS and (valid_issues is None or n in valid_issues):
                    issues[n] += 5

            sessions_meta.append(
                {
                    "id": conv_id,
                    "in": s_in,
                    "out": s_out,
                    "cache": s_cache,
                    "tot": s_in + s_out + s_cache,
                    "unc": s_in + s_out,
                    "calls": s_calls,
                    "is_review": bool(REVIEW_RE.search(first_user)),
                    "pr": max(prs.items(), key=lambda x: x[1])[0] if prs else None,
                    "issue": max(issues.items(), key=lambda x: x[1])[0] if issues else None,
                }
            )

    return by_day, by_hour, all_sessions, totals, sessions_meta


def print_bar(val: float, max_val: float, width: int = 30) -> str:
    if max_val <= 0 or val <= 0:
        return ""
    n = max(1, int(round((val / max_val) * width)))
    return "█" * n


def aggregate_pr_issues(sessions_meta):
    pr_agg = defaultdict(
        lambda: {"in": 0, "out": 0, "cache": 0, "tot": 0, "unc": 0, "sess": 0, "impl": 0, "impl_s": 0, "rev": 0, "rev_s": 0}
    )
    iss_agg = defaultdict(
        lambda: {"in": 0, "out": 0, "cache": 0, "tot": 0, "unc": 0, "sess": 0, "impl": 0, "impl_s": 0, "rev": 0, "rev_s": 0}
    )
    for s in sessions_meta:
        if s["pr"]:
            v = pr_agg[s["pr"]]
            v["in"] += s["in"]
            v["out"] += s["out"]
            v["cache"] += s["cache"]
            v["tot"] += s["tot"]
            v["unc"] += s["unc"]
            v["sess"] += 1
            if s["is_review"]:
                v["rev"] += s["tot"]
                v["rev_s"] += 1
            else:
                v["impl"] += s["tot"]
                v["impl_s"] += 1
        if s["issue"]:
            v = iss_agg[s["issue"]]
            v["in"] += s["in"]
            v["out"] += s["out"]
            v["cache"] += s["cache"]
            v["tot"] += s["tot"]
            v["unc"] += s["unc"]
            v["sess"] += 1
            if s["is_review"]:
                v["rev"] += s["tot"]
                v["rev_s"] += 1
            else:
                v["impl"] += s["tot"]
                v["impl_s"] += 1
    return pr_agg, iss_agg


def print_summary(
    by_day,
    by_hour,
    all_sessions,
    totals,
    tz_offset: int,
    sessions_meta,
    by_pr: bool,
    pr_titles: dict[int, str],
    iss_titles: dict[int, str],
):
    if not by_day:
        print("Nenhum registro com tokens encontrado no período.")
        return

    days = []
    cur = min(by_day.keys())
    end = max(by_day.keys())
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)

    grand_total = totals["in"] + totals["out"] + totals["cache"]
    denom = totals["in"] + totals["cache"]
    cache_pct = (totals["cache"] / denom * 100) if denom else 0.0

    print(f"Período: {days[0].strftime('%d/%m/%Y')} a {days[-1].strftime('%d/%m/%Y')} (UTC{tz_offset:+d})")
    print(
        f"Sessões: {len(all_sessions)} | Chamadas: {totals['calls']:,} | Total: {grand_total/1e6:.2f}M"
    )
    print(
        f"Cache Read: {totals['cache']/1e6:.2f}M ({cache_pct:.1f}% hit) | "
        f"Input Novo: {totals['in']/1e6:.2f}M | Output: {totals['out']/1e6:.2f}M"
    )

    rev_s = [s for s in sessions_meta if s["is_review"]]
    impl_s = [s for s in sessions_meta if not s["is_review"]]
    rev_tot = sum(s["tot"] for s in rev_s)
    rev_unc = sum(s["unc"] for s in rev_s)
    impl_tot = sum(s["tot"] for s in impl_s)
    impl_unc = sum(s["unc"] for s in impl_s)
    tot_all = rev_tot + impl_tot
    unc_all = rev_unc + impl_unc
    if tot_all > 0:
        print("\n--- Revisão de PR vs Implementação ---")
        print(
            f"Revisão de PR:  {len(rev_s):3d} sess | {rev_tot/1e6:6.2f}M tot ({rev_tot/tot_all*100:4.1f}%) | "
            f"{rev_unc/1e6:5.2f}M novo ({(rev_unc/unc_all*100) if unc_all else 0:4.1f}%)"
        )
        print(
            f"Implementação:  {len(impl_s):3d} sess | {impl_tot/1e6:6.2f}M tot ({impl_tot/tot_all*100:4.1f}%) | "
            f"{impl_unc/1e6:5.2f}M novo ({(impl_unc/unc_all*100) if unc_all else 0:4.1f}%)"
        )

    print("\n--- Progressão Diária ---")
    max_day = max((v["in"] + v["out"] + v["cache"]) / 1e6 for v in by_day.values())
    for d in days:
        v = by_day.get(d)
        if not v or v["calls"] == 0:
            continue
        tot_m = (v["in"] + v["out"] + v["cache"]) / 1e6
        bar = print_bar(tot_m, max_day)
        print(f"{d.strftime('%d/%m')}  {bar:<30} {tot_m:5.1f}M ({len(v['sessions']):2d} sess)")

    print(f"\n--- Consumo ao Longo do Dia (00h–23h UTC{tz_offset:+d}) ---")
    max_hr = max(((by_hour[h]["in"] + by_hour[h]["out"] + by_hour[h]["cache"]) / 1e6) for h in range(24))
    for h in range(24):
        v = by_hour[h]
        tot_m = (v["in"] + v["out"] + v["cache"]) / 1e6
        bar = print_bar(tot_m, max_hr)
        print(f"{h:02d}h  {bar:<30} {tot_m:5.1f}M ({len(v['sessions']):2d} sess)")

    if by_pr:
        pr_agg, iss_agg = aggregate_pr_issues(sessions_meta)
        print("\n--- Top 10 PRs (heurístico por sessão | Impl vs Revisão) ---")
        for p, v in sorted(pr_agg.items(), key=lambda x: -x[1]["tot"])[:10]:
            t = f" | {pr_titles[p][:60]}" if p in pr_titles else ""
            print(
                f"PR #{p:<4} | {v['tot']/1e6:5.2f}M tot ({v['unc']/1e6:4.2f}M novo) | "
                f"Impl {v['impl']/1e6:5.2f}M ({v['impl_s']}s) / Rev {v['rev']/1e6:4.2f}M ({v['rev_s']}s){t}"
            )

        print("\n--- Top 10 Issues (heurístico por sessão) ---")
        for i, v in sorted(iss_agg.items(), key=lambda x: -x[1]["tot"])[:10]:
            t = f" | {iss_titles[i][:60]}" if i in iss_titles else ""
            print(f"#{i:<5} | {v['tot']/1e6:5.2f}M tot ({v['unc']/1e6:4.2f}M novo) | {v['sess']:2d} sess{t}")


def _apply_dark_theme(plt):
    plt.rcParams.update(
        {
            "figure.facecolor": "#0f1117",
            "axes.facecolor": "#161a23",
            "axes.edgecolor": "#2a3142",
            "axes.labelcolor": "#d8dee9",
            "text.color": "#e5e9f0",
            "xtick.color": "#a3b1c6",
            "ytick.color": "#d8dee9",
            "grid.color": "#232a38",
            "font.family": "DejaVu Sans",
        }
    )


def render_chart(by_day, by_hour, tz_offset: int, out_path: str):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    _apply_dark_theme(plt)

    days = []
    cur = min(by_day.keys())
    end = max(by_day.keys())
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)

    fig = plt.figure(figsize=(15, 11), dpi=160)
    gs = fig.add_gridspec(3, 1, height_ratios=[1.15, 1.0, 0.95], hspace=0.38)

    x = list(range(len(days)))
    labels = [d.strftime("%d/%m") for d in days]
    cache_m = [by_day[d]["cache"] / 1e6 for d in days]
    in_m = [by_day[d]["in"] / 1e6 for d in days]
    out_m = [by_day[d]["out"] / 1e6 for d in days]
    sess_cnt = [len(by_day[d]["sessions"]) for d in days]

    ax1 = fig.add_subplot(gs[0])
    ax1.bar(x, cache_m, color="#3b82f6", alpha=0.85, label="Cache Read (M)")
    ax1.bar(x, in_m, bottom=cache_m, color="#f59e0b", alpha=0.95, label="Input Novo (M)")
    bot2 = [c + i for c, i in zip(cache_m, in_m)]
    ax1.bar(x, out_m, bottom=bot2, color="#10b981", alpha=0.95, label="Output (M)")
    ax1.set_title(
        f"Progressao Diaria de Consumo ({days[0].strftime('%d/%m')} a {days[-1].strftime('%d/%m/%Y')})",
        fontsize=13,
        fontweight="bold",
        pad=10,
        loc="left",
    )
    ax1.set_ylabel("Tokens (Milhoes)")
    ax1.set_xticks(x)
    ax1.set_xticklabels(labels, rotation=35, ha="right", fontsize=9)
    ax1.grid(axis="y", linestyle="--", alpha=0.5)
    ax1.set_axisbelow(True)
    ax1.spines["top"].set_visible(False)

    ax1_r = ax1.twinx()
    ax1_r.plot(x, sess_cnt, color="#f43f5e", marker="o", linewidth=2, markersize=5, label="Sessoes/dia")
    ax1_r.set_ylabel("Sessoes ativas / dia", color="#f43f5e")
    ax1_r.tick_params(axis="y", labelcolor="#f43f5e")
    ax1_r.spines["right"].set_color("#f43f5e")
    ax1_r.spines["top"].set_visible(False)

    h1, l1 = ax1.get_legend_handles_labels()
    h2, l2 = ax1_r.get_legend_handles_labels()
    ax1.legend(h1 + h2, l1 + l2, loc="upper left", frameon=True, facecolor="#0f1117", edgecolor="#2a3142", fontsize=9)

    ax2 = fig.add_subplot(gs[1])
    cum_tot, cum_unc = [], []
    rt = ru = 0.0
    for d in days:
        rt += (by_day[d]["in"] + by_day[d]["out"] + by_day[d]["cache"]) / 1e6
        ru += (by_day[d]["in"] + by_day[d]["out"]) / 1e6
        cum_tot.append(rt)
        cum_unc.append(ru)

    ax2.fill_between(x, cum_tot, color="#3b82f6", alpha=0.22)
    ax2.plot(x, cum_tot, color="#60a5fa", linewidth=2.5, marker="o", markersize=4, label=f"Acumulado Total ({cum_tot[-1]:.1f}M)")
    ax2.set_title("Consumo Acumulado no Periodo", fontsize=13, fontweight="bold", pad=10, loc="left")
    ax2.set_ylabel("Total Acumulado (M)")
    ax2.set_xticks(x)
    ax2.set_xticklabels(labels, rotation=35, ha="right", fontsize=9)
    ax2.grid(axis="y", linestyle="--", alpha=0.5)
    ax2.spines["top"].set_visible(False)

    ax2_r = ax2.twinx()
    ax2_r.plot(
        x,
        cum_unc,
        color="#f59e0b",
        linewidth=2,
        linestyle="--",
        marker="s",
        markersize=3.5,
        label=f"Acumulado Sem Cache: In+Out ({cum_unc[-1]:.1f}M)",
    )
    ax2_r.set_ylabel("Sem Cache: In + Out (M)", color="#f59e0b")
    ax2_r.tick_params(axis="y", labelcolor="#f59e0b")
    ax2_r.spines["right"].set_color("#f59e0b")
    ax2_r.spines["top"].set_visible(False)

    h1, l1 = ax2.get_legend_handles_labels()
    h2, l2 = ax2_r.get_legend_handles_labels()
    ax2.legend(h1 + h2, l1 + l2, loc="upper left", frameon=True, facecolor="#0f1117", edgecolor="#2a3142", fontsize=9)

    ax3 = fig.add_subplot(gs[2])
    hrs = list(range(24))
    hr_cache = [by_hour[h]["cache"] / 1e6 for h in hrs]
    hr_in = [by_hour[h]["in"] / 1e6 for h in hrs]
    hr_out = [by_hour[h]["out"] / 1e6 for h in hrs]
    hr_sess = [len(by_hour[h]["sessions"]) for h in hrs]

    ax3.bar(hrs, hr_cache, color="#8b5cf6", alpha=0.85, label="Cache Read (M)")
    ax3.bar(hrs, hr_in, bottom=hr_cache, color="#f59e0b", alpha=0.95, label="Input Novo (M)")
    hbot2 = [c + i for c, i in zip(hr_cache, hr_in)]
    ax3.bar(hrs, hr_out, bottom=hbot2, color="#10b981", alpha=0.95, label="Output (M)")
    ax3.set_title(
        f"Consumo ao Longo do Dia (00h–23h UTC{tz_offset:+d}, acumulado do periodo)",
        fontsize=13,
        fontweight="bold",
        pad=10,
        loc="left",
    )
    ax3.set_ylabel("Tokens (Milhoes)")
    ax3.set_xlabel(f"Hora do dia (UTC{tz_offset:+d})")
    ax3.set_xticks(hrs)
    ax3.set_xticklabels([f"{h:02d}h" for h in hrs], fontsize=9)
    ax3.grid(axis="y", linestyle="--", alpha=0.5)
    ax3.set_axisbelow(True)
    ax3.spines["top"].set_visible(False)

    ax3_r = ax3.twinx()
    ax3_r.plot(hrs, hr_sess, color="#38bdf8", marker="o", linewidth=2, markersize=4.5, label="Sessoes unicas na hora")
    ax3_r.set_ylabel("Sessoes unicas", color="#38bdf8")
    ax3_r.tick_params(axis="y", labelcolor="#38bdf8")
    ax3_r.spines["right"].set_color("#38bdf8")
    ax3_r.spines["top"].set_visible(False)

    h1, l1 = ax3.get_legend_handles_labels()
    h2, l2 = ax3_r.get_legend_handles_labels()
    ax3.legend(h1 + h2, l1 + l2, loc="upper right", frameon=True, facecolor="#0f1117", edgecolor="#2a3142", fontsize=9)

    fig.suptitle(
        f"Antigravity — Consumo de Sessoes ({days[0].strftime('%d/%m')} a {days[-1].strftime('%d/%m/%Y')})",
        fontsize=16,
        fontweight="bold",
        y=0.985,
    )
    fig.text(
        0.99,
        0.008,
        "Fonte: ~/.gemini/antigravity-cli/brain/*/transcript.jsonl",
        ha="right",
        fontsize=8.5,
        color="#7c8a9e",
    )

    plt.savefig(out_path, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)
    print(f"\nGráfico geral salvo em: {out_path}")


def render_pr_chart(by_day, sessions_meta, pr_titles: dict[int, str], iss_titles: dict[int, str], out_path: str):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    pr_agg, iss_agg = aggregate_pr_issues(sessions_meta)
    top_prs = sorted(pr_agg.items(), key=lambda x: -x[1]["tot"])[:10]
    top_iss = sorted(iss_agg.items(), key=lambda x: -x[1]["tot"])[:10]
    if not top_prs and not top_iss:
        return

    _apply_dark_theme(plt)

    def short_label(num: int, title_map: dict[int, str], prefix: str) -> str:
        t = title_map.get(num, "")
        if not t:
            return f"{prefix}#{num}"
        clean = re.sub(r"^(feat|fix|chore|docs|refactor|ci|perf)(\([^)]+\))?:\s*", "", t, flags=re.I)
        if len(clean) > 42:
            clean = clean[:40].rstrip() + "..."
        return f"{prefix}#{num}  {clean}"

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(15, 11), dpi=160)
    fig.subplots_adjust(hspace=0.35, left=0.33, right=0.94, top=0.91, bottom=0.06)

    def draw_hbar(ax, items, title_map, prefix, heading, cache_color):
        if not items:
            ax.set_visible(False)
            return
        items_rev = list(reversed(items))
        y = list(range(len(items_rev)))
        labels = [short_label(num, title_map, prefix) for num, _ in items_rev]
        c_vals = [v["cache"] / 1e6 for _, v in items_rev]
        i_vals = [v["in"] / 1e6 for _, v in items_rev]
        o_vals = [v["out"] / 1e6 for _, v in items_rev]
        tots = [c + i + o for c, i, o in zip(c_vals, i_vals, o_vals)]

        ax.barh(y, c_vals, color=cache_color, alpha=0.88, label="Cache Read (M)")
        ax.barh(y, i_vals, left=c_vals, color="#f59e0b", alpha=0.95, label="Input Novo (M)")
        left2 = [c + i for c, i in zip(c_vals, i_vals)]
        ax.barh(y, o_vals, left=left2, color="#10b981", alpha=0.95, label="Output (M)")

        max_t = max(tots) if tots else 1
        ax.set_xlim(0, max_t * 1.28)
        for idx, ((_, v), tot) in enumerate(zip(items_rev, tots)):
            unc = v["unc"] / 1e6
            rev_note = f" | {v['rev_s']} rev" if v["rev_s"] else ""
            ax.text(
                tot + max_t * 0.012,
                idx,
                f"{tot:.1f}M  ({unc:.2f}M novo | {v['sess']} sess{rev_note})",
                va="center",
                ha="left",
                fontsize=8.8,
                color="#e5e9f0",
            )

        ax.set_yticks(y)
        ax.set_yticklabels(labels, fontsize=9.5)
        ax.set_title(heading, fontsize=13, fontweight="bold", pad=10, loc="left")
        ax.set_xlabel("Tokens (Milhoes)")
        ax.grid(axis="x", linestyle="--", alpha=0.5)
        ax.set_axisbelow(True)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.legend(loc="lower right", frameon=True, facecolor="#0f1117", edgecolor="#2a3142", fontsize=9)

    d0, d1 = min(by_day.keys()), max(by_day.keys())
    draw_hbar(ax1, top_prs, pr_titles, "PR ", "Top 10 PRs por Consumo de Tokens (inclui sessoes de revisao)", "#3b82f6")
    draw_hbar(ax2, top_iss, iss_titles, "Issue ", "Top 10 Issues por Consumo de Tokens (atribuicao heuristica)", "#8b5cf6")

    fig.suptitle(
        f"Antigravity — Consumo por PR e Issue ({d0.strftime('%d/%m')} a {d1.strftime('%d/%m/%Y')})",
        fontsize=16,
        fontweight="bold",
        y=0.97,
    )
    fig.text(
        0.94,
        0.015,
        "Fonte: ~/.gemini/antigravity-cli/brain/*/transcript.jsonl | Atribuicao pelo PR/issue dominante de cada sessao",
        ha="right",
        fontsize=8.5,
        color="#7c8a9e",
    )

    plt.savefig(out_path, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)
    print(f"Gráfico PR/Issue salvo em: {out_path}")


def main():
    args = parse_args()
    tz = timezone(timedelta(hours=args.tz))
    since = date.fromisoformat(args.since) if args.since else None
    until = date.fromisoformat(args.until) if args.until else None
    if args.days is not None and since is None:
        since = datetime.now(tz).date() - timedelta(days=args.days - 1)

    pr_titles: dict[int, str] = {}
    iss_titles: dict[int, str] = {}
    if args.by_pr and not args.no_gh:
        pr_titles, iss_titles = fetch_gh_titles(args.repo)

    valid_prs = set(pr_titles.keys()) if pr_titles else None
    valid_issues = set(iss_titles.keys()) if iss_titles else None

    by_day, by_hour, all_sessions, totals, sessions_meta = load_usage(
        args.brain_dir, args.tz, since, until, valid_prs=valid_prs, valid_issues=valid_issues
    )
    print_summary(by_day, by_hour, all_sessions, totals, args.tz, sessions_meta, args.by_pr, pr_titles, iss_titles)
    if by_day and not args.no_chart:
        render_chart(by_day, by_hour, args.tz, args.out)
        if args.by_pr:
            pr_out = args.pr_out
            if not pr_out:
                p = Path(args.out)
                pr_out = str(p.with_name(f"{p.stem}_pr_issues{p.suffix}"))
            render_pr_chart(by_day, sessions_meta, pr_titles, iss_titles, pr_out)


if __name__ == "__main__":
    main()
