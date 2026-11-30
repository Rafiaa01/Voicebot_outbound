# Twilio Outbound Calling

## 1. Project Title & Description

This project implements outbound phone calling using the **Twilio REST API**, integrated with a **FastAPI WebSocket server**. It initiates calls, connects answered calls to the server through a WebSocket using a public Dev Tunnel, and receives Twilio media events. Currently, incoming audio chunks are received and logged; AI speech processing and responses are not implemented yet.

## 2. Prerequisites & Installation

**Requirements:**
- Python
- Twilio account and phone number
- VS Code Dev Tunnels
- Twilio Account SID and Auth Token

**Install dependencies:**

```bash
pip install twilio fastapi uvicorn python-dotenv
```

**Configure environment variables** in a `.env` file in the project root:

```env
TWILIO_ACCOUNT_SID=your_account_sid
TWILIO_AUTH_TOKEN=your_auth_token
TWILIO_PHONE_NUMBER=your_twilio_phone_number

APP_HOST=0.0.0.0
APP_PORT=8000
```

## 3. Basic Usage

**Step 1: Start the FastAPI server**

```bash
uvicorn app.main:application --host 0.0.0.0 --port 8000 --reload
```

**Step 2: Start a VS Code Dev Tunnel**

Expose port `8000` publicly and keep the tunnel active.

**Step 3: Configure the WebSocket URL in `outbound.py`**

```text
wss://YOUR-TUNNEL-URL/twilio/media
```

**Step 4: Initiate an outbound call**

Open another terminal and run:

```bash
python outbound.py
```

Twilio initiates the call. Once answered, it connects to the FastAPI WebSocket endpoint and sends media events (`connected`, `start`, `media`, and `stop`).