"""Check SP and settlement using a temporary Go instance and a silent Windows client."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import time

import requests

from private_desktop import run
from qa_web_streaming import ROOT, backend


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--server", required=True, type=Path)
    p.add_argument("--client", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    args = p.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    log = output / "client.log"
    with backend(args.server.resolve()) as origin, TemporaryDirectory() as temp:
        scratch = Path(temp)
        http = requests.Session()
        http.trust_env = False

        def api(path, token="", **fields):
            response = http.request("POST" if fields else "GET", origin + path, json=fields or None,
                                    headers={"Authorization": "Bearer " + token}, timeout=5)
            response.raise_for_status()
            return response.json()

        accounts = [api("/api/register", name="qa_" + secrets.token_hex(4),
                        password=secrets.token_hex(12)) for _ in range(2)]
        ids = [a["profile"]["id"] for a in accounts]
        def command(i, action, **fields):
            return api("/api/command", accounts[i]["token"], action=action, **fields)
        def state(i):
            return api("/api/state", accounts[i]["token"])
        def points(battle):
            return [next(u["sp"] for u in battle["units"] if u["player"] == pid) for pid in ids]

        room = command(0, "create", name="Balance QA", map=4)["room"]["id"]
        command(1, "join", room=room)
        before = [state(i)["profile"] for i in range(2)]
        (scratch / "session.json").write_text(json.dumps({"token": accounts[0]["token"]}), encoding="utf8")
        game = args.client.resolve() / "Game.exe"
        harness = ROOT / "源码/tools/balance_acceptance.gd"
        with ThreadPoolExecutor(max_workers=1) as pool:
            process = pool.submit(run, [game, "--audio-driver", "Dummy", "--script", harness, "--",
                                        "--qa-endpoint=" + origin, "--scratch=" + temp,
                                        "--output=" + str(output)], log, 190)
            def captured(stage):
                deadline = time.monotonic() + 40
                while not (scratch / stage).is_file():
                    assert not process.done() and time.monotonic() < deadline, "Failed: " + stage + " (see client.log)"
                    time.sleep(.1)
            try:
                battle = command(0, "start")["room"]["battle"]
                assert points(battle) == [100, 100]
                captured("sp-100")
                samples = [points(battle)]
                for i, expected in [(0, [150, 100]), (1, [150, 150]), (0, [200, 150]),
                                    (1, [200, 200]), (0, [200, 200]), (1, [200, 200])]:
                    battle = command(i, "pass", generation=battle["generation"])["room"]["battle"]
                    assert points(battle) == expected
                    samples.append(expected)
                    if len(samples) in (2, 4):
                        captured("sp-" + str(expected[0]))
                assert battle["round"] == 4

                # The second player fires at their own position, keeping both
                # participants in the room through normal damage and settlement.
                deadline = time.monotonic() + 125
                last_turn = None
                while not battle.get("result"):
                    assert time.monotonic() < deadline, "Local duel did not settle"
                    actor = next(u for u in battle["units"] if u["seat"] == battle["active"])
                    gen = battle["generation"]
                    if gen != last_turn and battle["deadline"] > 0:
                        if actor["player"] == ids[0]:
                            command(0, "pass", generation=gen)
                        else:
                            command(1, "fire", generation=gen, weapon=0, angle=90, power=.005)
                        last_turn = gen
                    time.sleep(.15)
                    battle = state(0)["room"]["battle"]
                result = battle["result"]
                assert result["team"] == 0 and result["rewards"] == {str(ids[0]): 3000, str(ids[1]): 1500}, result
                captured("settlement")
                after = [state(i)["profile"] for i in range(2)]
                gold = [a["gold"] - b["gold"] for a, b in zip(after, before)]
                xp = [a["xp"] - b["xp"] for a, b in zip(after, before)]
                assert gold == [3000, 1500] and xp == [60, 20]
                for i in range(2):
                    command(i, "return")
                assert points(command(0, "start")["room"]["battle"]) == [100, 100]
                assert [state(i)["profile"]["gold"] for i in range(2)] == [a["gold"] for a in after]
            finally:
                (scratch / "done").touch()
            run_result = process.result(timeout=25)
            assert run_result["exit_code"] == 0 and "ERROR:" not in log.read_text("utf8"), "See client.log"
        report = {"passed": True, "server": api("/health")["version"], "client": "Windows",
                  "private_desktop": True, "audio": "Dummy", "sp_by_turn": samples,
                  "result_labels": ["+3000 G", "+1500 G"], "gold_delta": gold, "xp_delta": xp,
                  "new_match_start_sp": [100, 100]}
        (output / "report.json").write_text(json.dumps(report, indent=2), encoding="utf8")
        print(json.dumps(report))


if __name__ == "__main__":
    main()
