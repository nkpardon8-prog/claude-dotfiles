import json
import os
import re
import subprocess
import unittest

import rdmods
import rd_fit


def runner_subs(*names):
    """The named subs of rr_runner.pl, to run on their own."""
    with open(os.path.join(rdmods.STAGE, "rr_runner.pl")) as f:
        text = f.read()
    return "use strict; use warnings; use JSON::PP ();\n" + "".join(
        re.search(r"^sub %s (?:\(\) \{[^\n]*|\{.*?^\})\n" % n, text, re.S | re.M).group(0) for n in names)


def perl(code, data):
    p = subprocess.run(["/usr/bin/perl", "-e", code], input=json.dumps(data).encode(), capture_output=True, timeout=30)
    assert p.returncode == 0 and not p.stderr, p.stderr
    return json.loads(p.stdout)


# (readings, running [size MB, size cores, MB now, cores now], new job (MB, cores), blockers)
FIT_CASES = [
    (dict(free_mb=12000, busy=1.0, cores=8, io=0), [(600, 1, 500, 1)] * 4, (1000, 1.0), []),
    (dict(free_mb=12000, busy=8, cores=8, io=0), [(600, 2, 600, 2)] * 4, (1000, 1.0), ["cpu"]),
    (dict(free_mb=5000, busy=1, cores=8, io=0), [], (1000, 1.0), ["memory"]),
    (dict(free_mb=12000, busy=1, cores=8, io=80), [], (1000, 1.0), ["disk"]),
    (dict(free_mb=12000, busy=1, cores=8, io=0), [(9000, 1, 500, 1)], (1000, 1.0), ["memory"]),      # still growing
    (dict(free_mb=12000, busy=8.5, cores=8, io=0), [(600, 1, 600, 1)], (1000, 1.0), ["cpu"]),        # outside work
    (dict(free_mb=12000, busy=6, cores=8, io=0), [(600, 1, 900, 6)], (1000, 2.0), []),               # above its size
    (dict(free_mb=12000, busy=6, cores=8, io=0), [(600, 1, 900, 6)], (1000, 3.0), ["cpu"]),
    (dict(free_mb=5096, busy=0, cores=8, io=40), [], (1000, 1.0), []),                               # exactly at the limits
    (dict(free_mb=5095, busy=0, cores=8, io=40.01), [], (1000, 1.0), ["memory", "disk"]),
    (dict(free_mb=12000, busy=0, cores=8, io=0), [(6000, 3, 0, 0)], (3000, 1.0), ["memory"]),        # not sampled yet
    (dict(free_mb=12000, busy=None, cores=4, io=None), [], (1000, 5.0), ["cpu"]),
    (dict(free_mb=100, busy=9, cores=4, io=90), [], (1000, 1.0), ["cpu", "memory", "disk"]),
]


def job(run, mb=500, cpu=0.0, cmd="npm test", db_mb=0):
    return {"run": run, "slot": 0, "start": 0, "started": 1, "cmd": cmd, "mb": mb, "cpu_s": cpu, "db_mb": db_mb, "db_cpu_s": 0}


def row(t, jobs, wait=1, free=12000, busy=1.0, io=0):
    return {"t": t, "free_mb": free, "total_mb": 16000, "cores": 8, "busy": busy, "io": io, "wait": wait, "jobs": jobs}


class Fit(unittest.TestCase):
    def test_the_replay_and_the_runner_apply_one_rule(self):
        for readings, running, new, want in FIT_CASES:
            self.assertEqual(rd_fit.blockers(readings, running, new), want, (readings, running, new))
        got = perl(runner_subs("fit_check") + "my $c = JSON::PP->new->decode(join '', <STDIN>);"
                   "print JSON::PP->new->encode([map { [fit_check(@$_[0 .. 2])] } @$c]);", FIT_CASES)
        self.assertEqual(got, [c[3] for c in FIT_CASES])

    def test_the_runner_and_the_watcher_name_a_command_alike(self):
        argvs = [["npm", "test"], ["npx", "vitest", "run", "--shard=1/4"], ["npx", "vitest", "--shard", "2/4", "a.ts"],
                 ["x", "--shard=1/2", "--shard", "2/2"], ["echo", "caf\u00e9 \u2713", ""], ["y", "z" * 200], ["y", "\u00e9" * 100],
                 ["x", "--no--shard", "1", "a--shard=b", "--shard-count", "2"], ["--shard", "3/4"], ["-e", "SECRET=1", "A=b", "tab\there"]]
        got = perl("my %h;" + runner_subs("redact_argv", "fit_key") + """
            my $argvs = JSON::PP->new->utf8->decode(join '', <STDIN>);
            my @out;
            for my $argv (@$argvs) {
                utf8::encode($_) for @$argv;    # to_bytes
                $h{argv} = $argv;
                my $cmd = redact_argv();
                push @out, [unpack('H*', $cmd), fit_key('repo.1', $cmd)];
            }
            print JSON::PP->new->encode(\\@out);""", argvs)
        for argv, (cmd, key) in zip(argvs, got):
            as_read = bytes.fromhex(cmd).decode("utf-8", "replace")      # rd-fitlog.py read
            self.assertEqual(rd_fit.rd_fitlog.command_key("repo.1", as_read), key, argv)
        self.assertEqual([got[i][1] for i in (1, 7, 8)], [
            "repo.1 npx vitest run --shard", "repo.1 x --no--shard 1 a--shard=<redacted> --shard-count 2", "repo.1 --shard"])

    def test_a_wait_is_judged_every_15_seconds(self):
        got = perl("""our ($now, @judged); BEGIN { *CORE::GLOBAL::time = sub () { $now } }
            my ($wgate, $label, $fit_shadow_at);
            sub fit_verdict { push @judged, $now; (fit => []) } sub log_open { undef }
            """ + runner_subs("FIT_SHADOW_EVERY_S", "record_only", "fit_shadow") + """
            for (100, 105, 114, 115, 129, 130) { $now = $_; fit_shadow('waiting') }
            print JSON::PP->new->encode(\\@judged);""", [])
        self.assertEqual(got, [100, 115, 130])

    def test_a_shadow_error_is_swallowed_and_the_runners_own_signal_is_not(self):
        got = perl("""my ($wgate, $label, $fit_shadow_at, $err);
            sub FIT_SHADOW_EVERY_S () { 15 } sub fit_verdict { die $err } sub log_open { undef }
            """ + runner_subs("record_only", "fit_shadow") + """
            my @out;
            for (["broken"], [{ code => 143 }]) {
                $err = $_->[0];
                push @out, eval { fit_shadow('admitted'); 1 } ? 'went on' : $@->{code};
            }
            print JSON::PP->new->encode(\\@out);""", [])
        self.assertEqual(got, ["went on", 143])

    def test_replay_counts_only_minutes_with_waiting_runs(self):
        rows = [row(0, [job("a")]), row(60, [job("a", cpu=60)]), row(120, [job("a", cpu=120)], wait=0)]
        out = rd_fit.replay(rows)
        self.assertEqual((out["min"], out["wait_min"], out["room_min"]), (2, 1, 1))

    def test_a_break_in_the_record_is_not_counted(self):
        self.assertEqual(rd_fit.replay([row(0, []), row(5000, [])])["min"], 0)

    def test_replay_leaves_a_run_missing_from_the_sample_out(self):
        rows = [row(0, [job("a")]), row(15, [job("a")]), row(30, [])]
        self.assertEqual(rd_fit.replay(rows)["judged"], 2)

    def test_a_run_seen_once_counts_only_when_it_is_already_over(self):
        events = [dict(event="admitted", run=r, wgate="-", fit=[], known=True, mb=1000) for r in ("big", "small", "twice")]
        rows = [row(0, [job("big", mb=1500), job("small"), job("twice", mb=1500)]), row(15, []),
                row(20, []), row(30, [job("twice", mb=1500)]), row(45, []), row(50, [])]
        self.assertEqual(rd_fit.shadow_summary(events, rows)["outgrew"]["known"], {"runs": 2, "over": 2})

    def test_shadow_summary(self):
        def event(run, kind, fit, known=True, mb=1000, wgate="-"):
            return json.dumps(dict(t=1, run=run, event=kind, wgate=wgate, fit=fit, known=known, mb=mb, cores=1))
        lines = [event("a", "waiting", [], wgate="spare"), event("a", "waiting", ["cpu"], wgate="spare"),
                 event("a", "admitted", []), event("b", "admitted", ["cpu", "memory"]),
                 event("c", "admitted", [], known=False, mb=100), event("d", "admitted", [], mb=1),
                 json.dumps(dict(t=1, run="e", event="admitted", wgate="-", fit="no-data")),
                 "garbage", "[]", '{"fit": [], "mb": "x"}', "[" * 100000]
        rows = [row(0, [job(r) for r in "abcd"]), row(15, [job("a", mb=900), job("b", mb=900, db_mb=200), job("c"), job("d")]),
                row(30, [job("d")]), row(45, [job("d")])]
        out = rd_fit.shadow_summary(rd_fit.shadow_events(lines), rows)
        self.assertEqual(out, {
            "admitted": 4, "waiting": 2, "no_data": 1, "waited_but_fit": {"spare": 1},
            "admitted_but_no_fit": {"cpu": 1, "memory": 1}, "admitted_but_no_fit_total": 1, "known_share": .75,
            "outgrew": {"known": {"runs": 2, "over": 1}, "unknown": {"runs": 1, "over": 1}}})   # d has not ended


if __name__ == "__main__":
    unittest.main()
