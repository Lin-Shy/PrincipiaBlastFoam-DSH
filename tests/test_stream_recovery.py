"""Truncation regressions with simulated traffic only."""
import json
from pathlib import Path
import sys
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'experiments/end2end'))
from multi_harness_gateway import MultiHarnessGate


def reply(reason):
    delta = {"content": "done"} if reason=="stop" else {
        "tool_calls": [{"index":0,"id":"unfinished","function":{"name":"write","arguments":"{"}}]
    }
    obj = {"choices":[{"delta":delta,"finish_reason":reason}],
           "usage":{"prompt_tokens":20,"completion_tokens":8,"total_tokens":28}}
    return ("data: "+json.dumps(obj)+"\n\ndata: [DONE]\n\n").encode()


def test_discard_partial_and_charge_regeneration(tmp_path):
    sent=[]
    body={"messages":[{"role":"system","content":"original"},{"role":"user","content":"task"}]}
    def forward(b):
        sent.append(b)
        return reply("length" if len(sent)==1 else "stop")
    g=MultiHarnessGate(tmp_path/"run","mock",2,8,forward, recover_length=True,max_upstream_attempts=2)
    raw,data=g.call_openai_core(body)
    assert data["content"]=="done" and not data["tool_calls"]
    assert body["messages"][0]["content"]=="original" and len(sent)==2
    assert "discarded" in sent[1]["messages"][0]["content"] and b"unfinished" not in raw
    assert all(r["max_tokens"]==8 for r in sent)
    events=json.loads((g.root/"ledger.json").read_text())["events"]
    assert events[0]["delivery"]=="discarded_truncation" and events[1]["recovery_of"]==1
    assert sum(r["usage"]["total_tokens"] for r in events)==56


@pytest.mark.parametrize("budget,expected", [(1,1),(3,2)])
def test_truncation_never_leaks_or_loops(tmp_path,budget,expected):
    g=MultiHarnessGate(tmp_path/"run","mock",budget,8,lambda _:reply("length"),recover_length=True)
    with pytest.raises(PermissionError,match="truncated"):
        g.call_openai_core({"messages":[]})
    assert len(g.events)==expected and all(e["delivery"]=="discarded_truncation" for e in g.events)


def test_transport_uses_same_attempt_budget(tmp_path):
    called=[]
    def forward(body):
        called.append(1)
        if len(called)==1:
            raise TimeoutError
        return reply("length")
    g=MultiHarnessGate(tmp_path/"run","mock",4,8,forward,retry_backoff_s=0,recover_length=True,max_upstream_attempts=2)
    with pytest.raises(PermissionError,match="truncated_no_remaining_budget"):
        g.call_openai_core({"messages":[]})
    assert len(g.events)==1 and len(g.events[0]["attempts"])==len(called)==2
    with pytest.raises(PermissionError,match="upstream_attempt_limit"):
        g.call_openai_core({"messages":[]})


def test_legacy_mode_preserves_single_request(tmp_path):
    g=MultiHarnessGate(tmp_path/"run","mock",2,8,lambda _:reply("length"))
    assert g.call_openai_core({"messages":[]})[1]["finish_reason"]=="length" and len(g.events)==1

