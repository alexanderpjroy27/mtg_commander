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
    allow_origins=["*"],   # fine for dev + Render
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", response_class=HTMLResponse)
def serve_index():
    """Serve the Commander UI."""
    index_path = os.path.join(STATIC_DIR, "index.html")
    with open(index_path, "r", encoding="utf-8") as f:
        return f.read()


# -------------------------------------------------
# Game state models
# -------------------------------------------------

class Token(BaseModel):
    id: str
    name: str
    count: int = 1


class Player(BaseModel):
    id: str
    name: str
    life: int = 40
    tokens: List[Token] = []


class GameRoom:
    def __init__(self, room_id: str):
        self.room_id = room_id
        self.players: Dict[str, Player] = {}
        self.connections: Dict[str, WebSocket] = {}

        # Turn tracking
        self.turn_order: List[str] = []
        self.current_turn_index: int = 0

        # Host: first player to join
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
    player = Player(id=player_id, name=body.playerName, life=40, tokens=[])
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
# Optional MTG search (future use)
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
    player_id: Optional[str] = None

    try:
        while True:
            data = await websocket.receive_json()
            event = data.get("event")

            # ------------- Registration -------------
            if player_id is None:
                if event != "register":
                    continue
                pid = data.get("playerId")
                if not pid or pid not in room.players:
                    continue
                player_id = pid
                room.connections[player_id] = websocket

                await websocket.send_json(room_state_payload(room))
                await broadcast_room(room, room_state_payload(room))
                continue

            # ------------- Life updates -------------

            if event == "update_life":
                target = data["playerId"]
                delta = int(data["delta"])
                if target in room.players:
                    room.players[target].life += delta
                await broadcast_room(room, room_state_payload(room))

            elif event == "set_life":
                target = data["playerId"]
                value = int(data["value"])
                if target in room.players:
                    room.players[target].life = value
                await broadcast_room(room, room_state_payload(room))

            elif event == "sync_request":
                await websocket.send_json(room_state_payload(room))

            # ------------- Turn progression -------------

            elif event == "next_turn":
                if room.turn_order:
                    room.current_turn_index = (room.current_turn_index + 1) % len(room.turn_order)
                await broadcast_room(room, room_state_payload(room))

            # ------------- Start roll (high/low) -------------

            elif event == "start_roll":
                # Only host can trigger
                if player_id != room.host_id:
                    continue

                mode = data.get("mode", "high")
                if mode not in ("high", "low"):
                    mode = "high"

                # roll a d20 for each player in turn order
                rolls: Dict[str, int] = {}
                for pid in room.turn_order:
                    rolls[pid] = random.randint(1, 20)

                if not rolls:
                    continue

                if mode == "high":
                    best_value = max(rolls.values())
                else:
                    best_value = min(rolls.values())

                winners = [pid for pid, v in rolls.items() if v == best_value]
                winner_id = random.choice(winners)

                room.start_roll_mode = mode
                room.start_roll_results = rolls
                room.start_roll_winner_id = winner_id

                try:
                    room.current_turn_index = room.turn_order.index(winner_id)
                except ValueError:
                    room.current_turn_index = 0

                await broadcast_room(room, room_state_payload(room))

            # ------------- Tokens -------------

            elif event == "add_token":
                target = data.get("playerId")
                name = (data.get("name") or "").strip()
                if not name or target not in room.players:
                    continue
                token_id = str(uuid.uuid4())[:8]
                token = Token(id=token_id, name=name, count=1)
                p = room.players[target]
                # Need to reassign list for Pydantic model to pick up changes
                p.tokens = (p.tokens or []) + [token]
                await broadcast_room(room, room_state_payload(room))

            elif event == "update_token":
                target = data.get("playerId")
                token_id = data.get("tokenId")
                delta = int(data.get("delta", 0))
                if target not in room.players or not token_id or delta == 0:
                    continue
                p = room.players[target]
                changed = False
                new_tokens: List[Token] = []
                for t in p.tokens or []:
                    if t.id == token_id:
                        new_count = t.count + delta
                        if new_count < 0:
                            new_count = 0
                        new_tokens.append(Token(id=t.id, name=t.name, count=new_count))
                        changed = True
                    else:
                        new_tokens.append(t)
                if changed:
                    p.tokens = new_tokens
                    await broadcast_room(room, room_state_payload(room))

            elif event == "remove_token":
                target = data.get("playerId")
                token_id = data.get("tokenId")
                if target not in room.players or not token_id:
                    continue
                p = room.players[target]
                new_tokens = [t for t in (p.tokens or []) if t.id != token_id]
                if len(new_tokens) != len(p.tokens or []):
                    p.tokens = new_tokens
                    await broadcast_room(room, room_state_payload(room))

            # ------------- WebRTC signaling -------------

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
