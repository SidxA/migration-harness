"""Token accounting: resumed Codex sessions report cumulative usage, so the last value counts, not the sum."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))
sys.path.insert(0, str(ROOT / "harness/common"))
import collect  # noqa: E402


def tc(inp, cached, out=10):
    return {"payload": {"type": "token_count", "info": {"total_token_usage": {
        "input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out, "reasoning_output_tokens": 0}}}}


STOP = {"payload": {"type": "task_complete"}}


class SessionTokens(unittest.TestCase):
    def write(self, d, name, events):
        p = Path(d) / name
        p.write_text("".join(json.dumps(e) + "\n" for e in events))
        return p

    def test_resumed_session_last_value_and_split(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.write(d, "s.jsonl", [tc(100, 60), tc(250, 200), STOP, tc(400, 330), STOP])
            t = collect.session_tokens([p])
        self.assertEqual((t["input_tokens"], t["cached_input_tokens"]), (400, 330))
        self.assertEqual(t["uncached_input_tokens"], 70)
        self.assertEqual(t["uncached_input_tokens_before_first_stop"], 50)
        self.assertEqual(t["uncached_input_tokens_gate"], 20)
        self.assertEqual((t["model_calls"], t["model_calls_before_first_stop"]), (3, 2))

    def test_time_capped_session_counts_everything_before_stop(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.write(d, "s.jsonl", [tc(100, 60), tc(300, 200)])
            t = collect.session_tokens([p])
        self.assertEqual(t["uncached_input_tokens"], 100)
        self.assertEqual(t["uncached_input_tokens_before_first_stop"], 100)
        self.assertEqual(t["uncached_input_tokens_gate"], 0)

    def test_no_token_events(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(collect.session_tokens([self.write(d, "s.jsonl", [STOP])]))


class FinalUsage(unittest.TestCase):
    def test_last_turn_per_thread(self):
        try:
            from harness_agent import final_usage
        except ImportError:   # harbor not installed in this interpreter
            self.skipTest("harbor not importable")
        ev = [{"type": "thread.started", "thread_id": "a"}, {"type": "turn.completed", "usage": {"input_tokens": 100}},
              {"type": "thread.started", "thread_id": "a"}, {"type": "turn.completed", "usage": {"input_tokens": 150}}]
        self.assertEqual(list(final_usage(ev).values()), [{"input_tokens": 150}])


if __name__ == "__main__":
    unittest.main()
