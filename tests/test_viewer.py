"""The replay page's web server: what it serves, and what it tells the page."""

import asyncio
import json

from kestrel.analysis import viewer as viewer_module
from kestrel.analysis.config import ViewerConfig
from kestrel.analysis.viewer import Viewer, find_browser, window_command
from kestrel.protocol import messages
from kestrel.protocol.result import BallLaunch, ClubDelivery, ShotQuality, ShotResult


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def measured(shot_id="s1", ok=True, **ball) -> ShotResult:
    launch = dict(
        speed_mps=70.0, vla_deg=12.0, hla_deg=3.0, total_spin_rpm=2800.0, spin_axis_deg=-8.0
    )
    quality = ShotQuality(ok=ok, flags=[] if ok else ["few_positions"])
    return ShotResult(
        shot_id=shot_id, ball=BallLaunch.from_angles(**(launch | ball)), quality=quality
    )


def clip(shot_id="s1", frames=3, width=8, height=4):
    message = messages.Replay(
        shot_id=shot_id, camera=0, width=width, height=height, n_frames=frames, fps=487.8, impact=1
    )
    return message, bytes(range(frames * width * height))


async def get(port: int, path: str, method: str = "GET") -> tuple[int, str, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    await writer.drain()
    data = await reader.read()
    writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), head.decode("latin-1"), body


def test_the_state_follows_a_shot_from_impact_to_landing():
    viewer = Viewer(ViewerConfig())
    assert viewer.state()["shots"] == [] and not viewer.state()["ready"]

    viewer.set_ready(True, True)
    viewer.set_club("Driver", "DR")
    viewer.shot_received("s1", "double")
    (shot,) = viewer.state()["shots"]
    assert shot["status"] == "measuring" and shot["mode"] == "double" and "ball" not in shot

    viewer.shot_measured(measured())
    viewer.clip(*clip())
    shot = viewer.state()["shots"][0]
    assert shot["status"] == "measured"
    assert shot["ball"] == {
        "speed_mps": 70.0,
        "vla_deg": 12.0,
        "hla_deg": 3.0,
        "spin_rpm": 2800,
        "spin_axis_deg": -8.0,
    }
    assert shot["clip"] == {
        "width": 8,
        "height": 4,
        "frames": 3,
        "fps": 487.8,
        "impact": 1,
        "camera": 0,
    }

    # What the golf simulator made of it goes to the last shot it was sent.
    viewer.flight({"carry": 221.07, "total": 239.3, "apex": 24.1, "lateral": -1.63, "roll": 18.3})
    assert viewer.state()["shots"][0]["flight"] == {
        "carry_m": 221.1,
        "total_m": 239.3,
        "apex_m": 24.1,
        "lateral_m": -1.6,
    }
    assert viewer.state()["club"] == {"name": "Driver", "id": "DR"} and viewer.state()["ready"]
    json.dumps(viewer.state())  # plain JSON types only


def test_the_club_is_shown_when_it_was_measured():
    viewer = Viewer(ViewerConfig())
    viewer.shot_measured(measured("a"))
    assert "club_data" not in viewer.state()["shots"][0]

    result = measured("b")
    result.club = ClubDelivery(
        speed_mps=50.0123, path_deg=2.349, attack_deg=-3.26, face_deg=1.44, face_estimated=True
    )
    viewer.shot_measured(result)
    assert viewer.state()["shots"][0]["club_data"] == {
        "speed_mps": 50.012,
        "path_deg": 2.35,
        "attack_deg": -3.3,
        "face_deg": 1.4,
        "face_estimated": True,
        "smash": 1.4,
    }

    # A fast swing: no attack angle. The page shows a dash for it.
    result = measured("c")
    result.club = ClubDelivery(speed_mps=50.0, path_deg=0.0, face_deg=0.5, face_estimated=True)
    viewer.shot_measured(result)
    assert viewer.state()["shots"][0]["club_data"]["attack_deg"] is None
    json.dumps(viewer.state())


def test_doubtful_and_rejected_shots_and_shots_without_spin():
    viewer = Viewer(ViewerConfig())
    viewer.shot_received("a", "single")
    viewer.shot_rejected("a", "the ball was found in only one camera")
    viewer.shot_measured(measured("b", ok=False, total_spin_rpm=None))
    viewer.flight({"carry": 100.0})  # the simulator was not sent either of them
    newest, older = viewer.state()["shots"]
    assert newest["id"] == "b" and newest["status"] == "doubtful"
    assert newest["flags"] == ["few_positions"] and newest["ball"]["spin_rpm"] is None
    assert older["status"] == "rejected" and "one camera" in older["reason"]
    assert "flight" not in newest and "flight" not in older


def test_only_the_last_shots_and_their_clips_are_kept():
    viewer = Viewer(ViewerConfig(keep_shots=3))
    for n in range(5):
        viewer.shot_measured(measured(f"s{n}"))
        viewer.clip(*clip(f"s{n}"))
    assert [s["id"] for s in viewer.state()["shots"]] == ["s4", "s3", "s2"]
    assert set(viewer._clips) == {"s2", "s3", "s4"}
    # A clip whose size does not match what it says is not kept.
    message, payload = clip("s4", frames=5)
    viewer.clip(message, payload[:-1])
    assert viewer.state()["shots"][0]["clip"]["frames"] == 3


def test_pages_state_and_clips_over_http():
    async def scenario():
        viewer = Viewer(ViewerConfig(port=0))
        await viewer.start()
        viewer.shot_measured(measured("shot 1/a"))  # an id that needs escaping in a URL
        message, payload = clip("shot 1/a")
        viewer.clip(message, payload)
        port = viewer.port
        out = {
            "page": await get(port, "/"),
            "state": await get(port, "/state"),
            "clip": await get(port, "/clip/shot%201%2Fa"),
            "no clip": await get(port, "/clip/nothing"),
            "elsewhere": await get(port, "/../config/analysis.toml"),
            "post": await get(port, "/", method="POST"),
        }
        # Something that is not HTTP at all gets no answer and does no harm.
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"\x00\x01 hello\r\n\r\n")
        await writer.drain()
        junk = await reader.read()
        writer.close()
        still = await get(port, "/state")
        await viewer.stop()
        return out, payload, junk, still

    out, payload, junk, still = run(scenario())
    status, head, body = out["page"]
    assert status == 200 and "text/html" in head and b"kestrel replay" in body
    assert "no-store" in head and "nosniff" in head
    status, head, body = out["state"]
    assert status == 200 and "application/json" in head
    assert json.loads(body)["shots"][0]["id"] == "shot 1/a"
    status, head, body = out["clip"]
    assert status == 200 and body == payload and f"Content-Length: {len(payload)}" in head
    assert out["no clip"][0] == 404 and out["elsewhere"][0] == 404 and out["post"][0] == 405
    assert junk.startswith(b"HTTP/1.1 400") and still[0] == 200


def test_the_page_is_told_of_every_change_as_it_happens():
    async def scenario():
        viewer = Viewer(ViewerConfig(port=0))
        await viewer.start()
        reader, writer = await asyncio.open_connection("127.0.0.1", viewer.port)
        writer.write(b"GET /events HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")

        async def next_state() -> dict:
            block = await reader.readuntil(b"\n\n")
            name, data = block.decode().strip().split("\n")
            assert name == "event: state" and data.startswith("data: ")
            return json.loads(data[len("data: ") :])

        first = await next_state()  # the state as it is, at once
        viewer.set_ready(True, True)
        second = await next_state()
        viewer.shot_measured(measured())
        third = await next_state()
        viewer.set_ready(True, True)  # no change: nothing is sent
        viewer.clip(*clip())
        fourth = await next_state()
        await viewer.stop()  # says so, then ends the stream
        rest = await reader.read()
        writer.close()
        return head, first, second, third, fourth, rest

    head, first, second, third, fourth, rest = run(scenario())
    assert b"text/event-stream" in head
    assert first["shots"] == [] and not first["ready"]
    assert second["ready"] and second["pi_connected"]
    assert third["shots"][0]["ball"]["speed_mps"] == 70.0 and "clip" not in third["shots"][0]
    assert fourth["shots"][0]["clip"]["frames"] == 3
    # The last thing a page hears: the service is stopping (its own window closes on this).
    assert rest == b"event: closing\ndata: {}\n\n"


def test_the_window_is_asked_for_at_the_configured_place():
    cfg = ViewerConfig(window=(1930, 20, 800, 500))
    command = window_command(cfg, "http://127.0.0.1:5379/", "browser.exe")
    assert command[0] == "browser.exe"
    # The place is also in the page's address: the page moves itself there.
    assert "--app=http://127.0.0.1:5379/?window=1930,20,800,500" in command
    assert "--window-position=1930,20" in command and "--window-size=800,500" in command
    # Its own profile, or a browser that is already open ignores the position.
    assert any(arg.startswith("--user-data-dir=") and "kestrel" in arg for arg in command)
    assert find_browser("no-such-browser-anywhere") is None


def test_a_window_left_open_from_last_time_is_used_again():
    """The service's own window says so when it listens; one that is there is not doubled."""

    async def scenario():
        viewer = Viewer(ViewerConfig(port=0, reuse_wait_s=3.0, browser="no-such-browser-anywhere"))
        await viewer.start()
        # A tab somebody opened by hand does not count as the service's window.
        tab_reader, tab = await asyncio.open_connection("127.0.0.1", viewer.port)
        tab.write(b"GET /events HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await tab.drain()
        await tab_reader.readuntil(b"\n\n")
        others = viewer.window_pages

        async def window_returns():
            await asyncio.sleep(0.3)  # the page left open finds the service again
            reader, writer = await asyncio.open_connection("127.0.0.1", viewer.port)
            writer.write(b"GET /events?window=1 HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            return writer

        returning = asyncio.create_task(window_returns())
        reused = await viewer.ensure_window()  # would fail to open one: there is no such browser
        counted = viewer.window_pages
        (await returning).close()
        tab.close()
        await viewer.stop()
        # With no window coming back, one is opened, which here cannot be done.
        alone = Viewer(ViewerConfig(port=0, reuse_wait_s=0.2, browser="no-such-browser-anywhere"))
        await alone.start()
        opened = await alone.ensure_window()
        await alone.stop()
        return others, reused, counted, opened

    others, reused, counted, opened = run(scenario())
    assert others == 0 and reused and counted == 1
    assert not opened


def test_the_last_replay_page_closing_is_noticed_and_a_reload_is_not(monkeypatch):
    """What lets the app say that it is still running when its window is closed."""
    monkeypatch.setattr(viewer_module, "_CLOSED_GRACE_S", 0.4)

    async def scenario():
        viewer = Viewer(ViewerConfig(port=0))
        closed: list[int] = []
        viewer.on_replay_closed = lambda: closed.append(viewer.replay_pages)
        await viewer.start()

        async def page() -> asyncio.StreamWriter:
            reader, writer = await asyncio.open_connection("127.0.0.1", viewer.port)
            writer.write(b"GET /events HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            await reader.readuntil(b"\n\n")  # it has the state
            return writer

        async def settle() -> None:
            await asyncio.sleep(1.2)  # far less than a keep-alive: the close itself is seen

        window, tab = await page(), await page()
        both = viewer.replay_pages
        window.close()
        await settle()
        one_left = list(closed)

        tab.close()  # a reload: gone, and back at once
        await asyncio.sleep(0.1)
        tab = await page()
        await settle()
        reloaded = list(closed)

        tab.close()
        await settle()
        gone = list(closed)

        last = await page()  # the service stopping takes its pages with it: not a close
        await viewer.stop()
        last.close()
        await asyncio.sleep(0.8)
        return both, one_left, reloaded, gone, list(closed)

    both, one_left, reloaded, gone, stopped = run(scenario())
    assert both == 2
    assert one_left == [] and reloaded == []
    assert gone == [0] and stopped == [0]
