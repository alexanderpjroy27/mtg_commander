from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
import httpx
import uuid
import random
from typing import Dict, List, Optional
import os

# -------------------------------------------------
# FastAPI app + static HTML setup
# -------------------------------------------------

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # Render will serve same-origin so this is safe
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Folder containing index.html
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

# Serve static assets under /static
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/", response_class=HTMLResponse)
def serve_index():
    """Serve our Commander UI."""
    with open(os.path.join(STATIC_DIR, "index.html"), "r", encoding="utf-8") as f:
        return f.read()


# -------------------------------------------------
# Game state models
# -------------------------------------------------

class Player(BaseModel):
    id: str
    name: str
    life: int = 40


class GameRoom:
    def __init__(self, room_id: str):
        self.room_id = room_id
        self.players: Dict[str, Player] = {}
        self.connections: Dict[str, WebSocket] = {}

        # Turn tracking
        self.turn_order: List[str] = []
        self.current_turn_index: int = 0

        # Host is first player to join
        self.host_id: Optional[str] = None

        # Start roll info
        self.start_roll_mode: Optional[str] = None   # "high" or "low"
        self.start_roll_results: Dict[str, int] = {} # playerId -> roll
        self.start_roll_winner_id: Optional[str] = None


rooms: Dict[str, GameRoom] = {}


def get_room(room_id: str) -> GameRoom:
    if room_id not in rooms:
        rooms[room_id] = GameRoom(room_id)
    return rooms[room_id]


# -------------------------------------------------
# REST routes
# -------------------------------------------------

@app.post("/rooms")
def create_room():
    room_id = str(uuid.uuid4())[:8]
    rooms[room_id] = GameRoom(room_id)
    return {"roomId": room_id}


class JoinRequest(BaseModel):
    playerName: str


@app.post("/rooms/{room_id}/join")
def join_room(room_id: str, body: JoinRequest):
    room = get_room(room_id)

    player_id = str(uuid.uuid4())[:8]
    player = Player(id=player_id, name=body.playerName)
    room.players[player_id] = player

    room.turn_order.append(player_id)

    if room.host_id is None:
        room.host_id = player_id

    return {
        "roomId": room_id,
        "playerId": player_id,
        "players": [p.dict() for p in room.players.values()],
    }


# -------------------------------------------------
# MTG API search (optional)
# -------------------------------------------------

@app.get("/search-card")
async def search_card(q: str):
    url = "https://api.magicthegathering.io/v1/cards"
    params = {"name": q}

    async with httpx.AsyncClient() as client:
        resp = await client.get(url, params=params, timeout=5.0)

    data = resp.json()
    cards = data.get("cards") or []

    results = []
    for c in cards[:10]:
        results.append({
            "name": c.get("name"),
            "manaCost": c.get("manaCost"),
            "type": c.get("type"),
            "rarity": c.get("rarity"),
            "set": c.get("set"),
            "text": c.get("text"),
            "imageUrl": c.get("imageUrl"),
        })

    return {"results": results}


# -------------------------------------------------
# Helpers
# -------------------------------------------------

def room_state_payload(room: GameRoom) -> dict:
    """Build state payload sent to clients."""
    turn_player_id: Optional[str] = None

    if room.turn_order:
        if room.current_turn_index >= len(room.turn_order):
            room.current_turn_index %= len(room.turn_order)
        turn_player_id = room.turn_order[room.current_turn_index]

    return {
        "event": "state_update",
        "players": [p.dict() for p in room.players.values()],
        "turnPlayerId": turn_player_id,
        "hostPlayerId": room.host_id,
        "startRoll": {
            "mode": room.start_roll_mode,
            "results": room.start_roll_results,
            "winnerId": room.start_roll_winner_id,
        },
    }


async def broadcast_room(room: GameRoom, msg: dict):
    dead = []
    for pid, ws in room.connections.items():
        try:
            await ws.send_json(msg)
        except:
            dead.append(pid)
    for pid in dead:
        room.connections.pop(pid, None)


# -------------------------------------------------
# WebSocket
# -------------------------------------------------

@app.websocket("/ws/{room_id}")
async def websocket_handler(websocket: WebSocket, room_id: str):
    await websocket.accept()

    room = get_room(room_id)
    player_id = None

    try:
        while True:
            data = await websocket.receive_json()
            event = data.get("event")

            # ----------- Registration -----------

            if player_id is None:
                if event != "register":
                    continue
                pid = data["playerId"]
                if pid not in room.players:
                    continue

                player_id = pid
                room.connections[player_id] = websocket

                # send full state
                await websocket.send_json(room_state_payload(room))
                await broadcast_room(room, room_state_payload(room))
                continue

            # ----------- Life update -----------

            if event == "update_life":
                target = data["playerId"]
                delta = int(data["delta"])
                if target in room.players:
                    room.players[target].life += delta
                await broadcast_room(room, room_state_payload(room))

            # ----------- Sync -----------

            elif event == "sync_request":
                await websocket.send_json(room_state_payload(room))

            # ----------- Next turn -----------

            elif event == "next_turn":
                if room.turn_order:
                    room.current_turn_index = (room.current_turn_index + 1) % len(room.turn_order)
                await broadcast_room(room, room_state_payload(room))

            # ----------- Start Roll (High/Low wins) -----------

            elif event == "start_roll":
                if player_id != room.host_id:
                    continue

                mode = data.get("mode", "high")
                if mode not in ("high", "low"):
                    mode = "high"

                # roll dice
                rolls = {pid: random.randint(1, 20) for pid in room.turn_order}

                if mode == "high":
                    best = max(rolls.values())
                else:
                    best = min(rolls.values())

                winners = [pid for pid, v in rolls.items() if v == best]
                winner_id = random.choice(winners)

                room.start_roll_mode = mode
                room.start_roll_results = rolls
                room.start_roll_winner_id = winner_id

                # Set first turn
                try:
                    room.current_turn_index = room.turn_order.index(winner_id)
                except:
                    room.current_turn_index = 0

                await broadcast_room(room, room_state_payload(room))

            # ----------- WebRTC Signaling -----------

            elif event in ("webrtc_offer", "webrtc_answer", "webrtc_ice"):
                to = data.get("to")
                if to in room.connections:
                    msg = data.copy()
                    msg["from"] = player_id
                    await room.connections[to].send_json(msg)

    except WebSocketDisconnect:
        pass
    finally:
        if player_id:
            room.connections.pop(player_id, None)
