"""Play two local desktop Web clients and exercise recoverable connection faults."""
import argparse
import json
from pathlib import Path
import secrets
import time

import requests
from playwright.sync_api import sync_playwright

from qa_web_streaming import EDGE, backend, local_site


BATTLE_READY = """BurningChariotNetwork.scene === 'battle' &&
    globalThis.BurningChariotBattleReady?.prepared && !BurningChariotBattleReady.loading"""
HEALTHY = "BurningChariotNetwork.transport === 'websocket' && BurningChariotNetwork.failures === 0"


def health(page):
    return page.evaluate("globalThis.BurningChariotNetwork")


def position(battle):
    unit = next(unit for unit in battle["units"] if unit["seat"] == 0)
    return {key: unit.get(key, 0) for key in ("x", "move_spent", "move_sequence")}


def channel_login(page, origin, fields):
    page.goto(origin + "/hd/play/", wait_until="domcontentloaded")
    page.wait_for_selector("#status[hidden]", state="attached", timeout=150000)
    page.wait_for_timeout(2000)
    for y, key in [(198, "name"), (270, "password")]:
        page.mouse.click(645, y)
        page.wait_for_timeout(250)
        page.keyboard.press("Control+A")
        page.keyboard.type(fields[key], delay=65)
        page.wait_for_timeout(180)
    with page.expect_response(lambda res: res.url.endswith("/api/login")) as response:
        page.mouse.click(806, 234)
    posted = response.value.request.post_data_json
    assert all(posted.get(key) == value for key, value in fields.items()), "Form missed a keystroke"
    assert response.value.ok, "Local manual login failed"
    page.wait_for_function("globalThis.BurningChariotNetwork?.scene === 'channel'")
    page.wait_for_timeout(2000)
    page.mouse.click(180, 282)
    page.wait_for_timeout(180)
    page.mouse.click(354, 670)
    page.wait_for_function("BurningChariotNetwork.scene === 'lobby'")
    return response.value.json()["token"]


class Faults:
    def __init__(self, events):
        self.events = events
        self.began = time.monotonic()
        self.connections = 0
        self.silent = False
        self.arm_move = False
        self.moves = {}
        self.dropped = None
        self.last_position = None

    def log(self, event, **details):
        self.events.append(dict(event=event, elapsed=round(time.monotonic() - self.began, 3), **details))

    def route(self, socket):
        server = socket.connect_to_server()
        self.connections += 1
        number = self.connections
        self.log("socket_open", connection=number)

        def outbound(raw):
            msg = json.loads(raw)
            payload = msg.get("payload") or {}
            if self.silent:
                self.log("short_silence_outbound", connection=number)
                return
            if self.arm_move and payload.get("action") == "move":
                self.moves[msg["id"]] = payload["request_id"]
            server.send(raw)

        def inbound(raw):
            msg = json.loads(raw)
            if self.silent:
                self.log("short_silence_inbound", connection=number)
                return
            frame_id = msg.get("id")
            if self.arm_move:
                if frame_id in self.moves and msg["status"] == 200:
                    self.last_position = position(msg["data"]["room"]["battle"])
                    if self.dropped is None:
                        self.dropped = self.moves[frame_id]
                        self.log("dropped_move_success", connection=number, id=frame_id,
                                 request_id=self.dropped, after=self.last_position)
                        return
                self.log("other_frame_delivered", connection=number, id=frame_id, kind=msg.get("type"))
            socket.send(raw)

        socket.on_message(outbound)
        server.on_message(inbound)
        socket.on_close(lambda code, reason: server.close(code=code, reason=reason))
        server.on_close(lambda code, reason: socket.close(code=code, reason=reason))


def run(args, upstream, origin, browser, report):
    http = requests.Session()
    http.trust_env = False
    tokens, pages = [], []
    faults = Faults(report["events"])
    direct_sockets = []
    rest_retries = []

    def record_retry(request):
        if faults.dropped and request.method == "POST" and request.url.endswith("/api/command"):
            payload = request.post_data_json
            if payload.get("request_id") == faults.dropped:
                rest_retries.append(payload["request_id"])
                faults.log("http_retry", request_id=payload["request_id"])

    def api(path, token="", data=None):
        response = http.request("POST" if data is not None else "GET", upstream + path, json=data,
                                headers={"Authorization": "Bearer " + token}, timeout=12)
        assert response.ok, (path, response.status_code, response.json().get("error"))
        return response.json()

    def command(i, action, **fields):
        return api("/api/command", tokens[i], {"action": action, "loading_barrier": True, **fields})

    def state(i=0):
        return api("/api/state", tokens[i])

    def battle():
        return state()["room"]["battle"]

    def check(name, **details):
        report["checks"][name] = details or True
        print(name, flush=True)

    def snap(name, i=0):
        pages[i].screenshot(path=str(args.report.parent / (name + ".png")))

    def chat(i, text):
        page = pages[i]
        page.locator("#canvas").focus()
        page.keyboard.press("Enter")
        page.keyboard.type(text, delay=45)
        page.keyboard.press("Enter")
        page.wait_for_timeout(800)
        for index in range(2):
            assert [item["text"] for item in state(index)["room"]["chat"]].count(text) == 1, text

    def host_turn():
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            b = battle()
            assert not b.get("result"), "Match ended early"
            if b["deadline"] > 0:
                if b["active"] == 0 and b["deadline"] - time.time() > 9:
                    pages[0].wait_for_timeout(600)
                    return b
                command(0 if b["active"] == 0 else 1, "pass", generation=b["generation"])
            pages[0].wait_for_timeout(150)
        raise AssertionError("Host did not receive an actionable turn")

    try:
        for i in range(2):
            fields = {"name": "qaw" + secrets.token_hex(4), "password": secrets.token_hex(8)}
            api("/api/register", data=fields)
            context = browser.new_context(viewport={"width": 1280, "height": 720},
                                          is_mobile=False, has_touch=False)
            page = context.new_page()
            pages.append(page)
            page.on("pageerror", lambda error: report["errors"].append(str(error)))
            if i == 0:
                page.route_web_socket("**/api/stream", faults.route)
                page.on("request", record_retry)
            else:
                page.on("websocket", lambda ws: direct_sockets.append(ws) if ws.url.endswith("/api/stream") else None)
            tokens.append(channel_login(page, origin, fields))
        check("desktop_form_login_and_channel")
        room = command(0, "create", name="Connection recovery QA", map=4)["room"]["id"]
        command(1, "join", room=room)
        command(1, "seat", seat=4)
        command(1, "ready", ready=True)
        for page in pages:
            page.wait_for_function("BurningChariotNetwork.scene === 'room'")
            page.wait_for_function("""BurningChariotResourceState.loaded.includes('map_4')
                                   && BurningChariotResourceState.loaded.includes('battle_fx')""", timeout=120000)
        host, guest = pages
        host.wait_for_timeout(1800)
        host.mouse.click(397, 36, delay=140)
        for page in pages:
            page.wait_for_function(BATTLE_READY, timeout=120000)
        match = battle()["id"]
        assert all(u["sp"] == 100 for u in battle()["units"])
        host.wait_for_timeout(1200)
        snap("01-battle")
        chat(0, "host chat before network tests")
        chat(1, "guest reply before network tests")
        check("two_player_match_and_bidirectional_chat")

        host_turn()
        host.mouse.click(780, 300)
        host.locator("#canvas").focus()
        start = position(battle())
        connections = faults.connections
        faults.arm_move = True
        with host.expect_response(lambda r: r.url.endswith("/api/command") and
                                  r.request.post_data_json.get("request_id") == faults.dropped
                                  and faults.dropped is not None, timeout=15000) as retry:
            host.keyboard.down("ArrowRight")
            host.wait_for_timeout(160)
            host.keyboard.up("ArrowRight")
        assert retry.value.ok, retry.value.status
        after = position(retry.value.json()["room"]["battle"])
        host.wait_for_timeout(4000)
        faults.arm_move = False
        assert start["x"] != after["x"], (start, after)
        assert after == faults.last_position == position(battle()), (start, after, faults.last_position)
        assert rest_retries == [faults.dropped], rest_retries
        assert connections == faults.connections and health(host)["transport"] == "websocket", (connections, faults.connections, health(host))
        assert any(e["event"] == "other_frame_delivered" for e in faults.events)
        check("lost_move_success_retried_once_without_double_movement_or_reconnect",
              request_id=faults.dropped, socket_count=connections, before=start, after=after)

        host_turn()
        host.keyboard.down("Space")
        host.wait_for_timeout(400)
        host.keyboard.up("Space")
        deadline = time.monotonic() + 15
        while not battle().get("shot") and time.monotonic() < deadline:
            host.wait_for_timeout(150)
        assert battle().get("shot"), "Space did not fire"
        snap("02-shot")
        generation = host_turn()["generation"]
        host.keyboard.press("F9")
        host.wait_for_timeout(800)
        assert battle()["generation"] != generation, "F9 did not advance the turn"
        check("keyboard_charged_shot_and_F9")

        baseline = faults.connections
        faults.silent = True
        # Make a state change while responses are suppressed, guaranteeing actual
        # traffic even when both players are still and the normal state is idle.
        command(1, "chat", text="state update during 3.5s silence")
        host.wait_for_timeout(3500)
        faults.silent = False
        host.wait_for_timeout(4000)
        assert any(e["event"] == "short_silence_inbound" for e in faults.events)
        assert faults.connections == baseline and health(host)["transport"] == "websocket"
        check("short_silence_preserves_socket", before=baseline, after=faults.connections)

        baseline = len(direct_sockets)
        stats = health(guest)
        assert baseline > 0 and stats["transport"] == "websocket"
        guest.evaluate("const until=performance.now()+18000; while (performance.now()<until) {}")
        guest.wait_for_timeout(5000)
        current = health(guest)
        assert current["transport"] == "websocket" and current["stream_packets"] > stats["stream_packets"]
        assert len(direct_sockets) == baseline and not direct_sockets[-1].is_closed()
        check("18s_renderer_stall_preserves_direct_socket", before=baseline, after=len(direct_sockets),
              packets_before=stats["stream_packets"], packets_after=current["stream_packets"])
        snap("03-after-renderer-stall", 1)

        baseline = faults.connections
        host.context.set_offline(True)
        try:
            host.wait_for_timeout(18000)
            offline = health(host)
            snap("04-offline")
        finally:
            host.context.set_offline(False)
        began = time.monotonic()
        host.wait_for_function(HEALTHY, timeout=40000)
        seconds = round(time.monotonic() - began, 3)
        assert offline["transport"] != "websocket" or offline["failures"] > 0, offline
        assert state()["room"]["id"] == room and battle()["id"] == match
        chat(0, "host resumed after offline")
        check("offline_recovery_preserves_room_battle_and_chat", offline=offline, recovered=health(host),
              recovery_seconds=seconds, connections_before=baseline, connections_after=faults.connections)
        snap("05-recovered")

        balances = [state(i)["profile"]["gold"] for i in range(2)]
        deadline = time.monotonic() + 140
        previous = None
        while time.monotonic() < deadline:
            b = battle()
            if b.get("result"):
                break
            if b["deadline"] > 0 and b["generation"] != previous:
                if b["active"] == 0:
                    command(0, "pass", generation=b["generation"])
                else:
                    command(1, "fire", generation=b["generation"], weapon=0, angle=90, power=.005)
                previous = b["generation"]
            host.wait_for_timeout(150)
        assert battle().get("result"), "Match did not settle"
        earned = [state(i)["profile"]["gold"] - balances[i] for i in range(2)]
        assert earned == [3000, 1500], earned
        host.wait_for_timeout(1200)
        snap("06-settlement")
        for page in pages:
            page.bring_to_front()
            page.mouse.click(640, 542, delay=140)
            page.wait_for_function("BurningChariotNetwork.scene === 'room'")
        host.wait_for_timeout(2200)
        assert all(m["ready"] for m in state()["room"]["members"])
        host.bring_to_front()
        host.mouse.click(397, 36, delay=150)
        for page in pages:
            page.wait_for_function(BATTLE_READY, timeout=45000)
        assert battle()["id"] != match and all(u["sp"] == 100 for u in battle()["units"])
        snap("07-second-match")
        check("settlement_return_auto_ready_and_second_match", rewards=earned)
        assert not report["errors"], report["errors"]
    except Exception:
        for i, page in enumerate(pages):
            if not page.is_closed():
                snap(f"failure-{i}", i)
        raise
    finally:
        http.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("web", "server", "report"):
        parser.add_argument("--" + flag, type=Path, required=True)
    args = parser.parse_args()
    if not (args.web / "hd/play/index.html").is_file() or not args.server.is_file():
        parser.error("Missing local Web release or server executable")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    report = {"completed": False, "environment": "loopback; temporary database; muted headless desktop",
              "web": args.web.name, "server": args.server.name, "checks": {}, "errors": [], "events": []}
    try:
        with backend(args.server.resolve()) as upstream, local_site(args.web.resolve(), upstream, []) as origin, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(EDGE), headless=True, args=[
                "--mute-audio", "--enable-unsafe-swiftshader", "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding", "--disable-backgrounding-occluded-windows"])
            try:
                run(args, upstream, origin, browser, report)
                report["completed"] = True
            finally:
                browser.close()
    except Exception as error:
        report["failure"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        args.report.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf8")


if __name__ == "__main__":
    main()
