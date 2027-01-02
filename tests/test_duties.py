import os
import time

import pytest

from omenfan import duties

LLAMA = "2.22 I slot print_timing: id  0 | task 0 | {}"


def text(rows):
    return ["".join(seg[0] for seg in r) for r in rows]


def ai(kind="text", **kw):
    d = duties.Duty("mistral-lan.service" if kind == "text" else "local-image-gen.service", user=True)
    d.pids, d.kind, d.ready, d.stats = [10], kind, True, duties.JournalStats(d.unit, True)
    d.slots = 3 if kind == "text" else 1
    for k, v in kw.items():
        setattr(d, k, v)
    return d


def test_only_hand_installed_units_count(tmp_path):
    sysd, home = tmp_path / "sys", tmp_path / "home"
    user = home / ".config/systemd/user"
    for p in (sysd / "multi-user.target.wants", user / "default.target.wants"):
        p.mkdir(parents=True)
    for p in (sysd / "mine.service", sysd / "snap.x.service", sysd / "cloud-init-network.service",
              sysd / "t@.service", user / "ai.service"):
        p.write_text("[Unit]\nDescription=Does things\n")
    os.symlink("/usr/lib/systemd/system/gdm3.service", sysd / "display-manager.service")
    os.symlink(user / "ai.service", user / "default.target.wants/ai.service")
    got = duties.list_units(str(home), str(sysd))
    assert [(d.name, d.user, d.enabled, d.description) for d in got] == [
        ("mine", False, False, "Does things"), ("ai", True, True, "Does things")]


def test_replies_tokens_and_speed_from_llama_server_lines():
    s = duties.JournalStats("x.service", True)
    now = time.time()
    s.feed(now - 7200, LLAMA.format("      total time =    9.00 ms /     8 tokens"))
    s.feed(now, LLAMA.format("prompt eval time =    1000.00 ms /  5000 tokens (1 ms per token)"))
    s.feed(now, LLAMA.format("       eval time =    1000.00 ms /    80 tokens (12 ms per token)"))
    s.feed(now, LLAMA.format("      total time =    2000.00 ms /  5080 tokens"))
    s.feed(now, LLAMA.format("       eval time =       1.00 ms /     2 tokens (1 ms per token)"))
    assert (s.today, s.tokens, s.speed, s.per_hour(now)) == (2, 82, 80.0, 1)


def test_images_from_sd_cli_lines():
    s = duties.JournalStats("x.service", True)
    s.feed(5.0, "stages: encode_prompt completed in 1.24 s, sample completed in 8 s, DGL execution completed in 11.35 s")
    s.feed(6.0, "stages: DGL execution completed in 950.00 ms")
    s.feed(7.0, "generate failed: RuntimeError: sd-cli rc=1")
    assert (s.today, s.speed, s.last_done) == (2, 0.95, 6.0)


@pytest.mark.parametrize("d,word", [
    (ai(busy=2), "working"), (ai(), "idle"), (ai(ready=False), "loading"), (ai(pids=[]), "down")])
def test_state(d, word):
    assert duties.state(d)[1] == word


def test_dashboard_rows_put_ai_first_and_show_the_job():
    plain = duties.Duty("omenfan-hold.service")
    plain.pids = [1]
    img = ai("image", busy=1, job="a bowl of ramen", job_secs=7.9)
    img.stats.today = 499
    assert text(duties.summary([plain, img, ai(busy=2), ai(pids=[])])) == [
        "\u25d0 AI images drawing 7s \u00b7 499 images today", "  a bowl of ramen",
        "\u25d0 AI text 2/3 requests \u00b7 none finished today", "\u2715 AI text down",
        "\u25cf omenfan-hold running"]


def test_full_page():
    now = 10000.0
    d = ai(busy=1, callers=["10.0.0.5"], ports=[("10.0.0.1", 11436)], since=now - 3700, memory=2 ** 31,
           model="mistral")
    d.stats.today, d.stats.last_done, d.stats.recent, d.stats.speed = 4, now - 61, [now - 61], 79.4
    [(title, rows)] = duties.panels([d], now)
    body = "\n".join(text(rows))
    assert title == "AI text"
    for part in ("working 1/3 requests", "10.0.0.5", "4 replies today \u00b7 1 in the last hour \u00b7 last 1m ago",
                 "79 tok/s", "mistral", ":11436 \u00b7 up 1h \u00b7 2.0 GB RAM"):
        assert part in body


def test_addresses_from_proc_net_tcp():
    assert duties._ip("E201A8C0") == "192.168.1.226"
    assert duties._ip("0000000000000000FFFF0000E201A8C0") == "192.168.1.226"
    assert duties._ip("0" * 32) == "::"


def test_a_broken_poll_keeps_the_last_snapshot(monkeypatch):
    m = duties.DutyMonitor(interval=0.01)
    good = [ai()]
    calls = []

    def poll():
        calls.append(1)
        if len(calls) > 1:
            m.stop()
            raise RuntimeError("odd service")
        return good
    monkeypatch.setattr(m, "poll", poll)
    m._loop()
    assert m.snapshot() == good and len(calls) == 2
