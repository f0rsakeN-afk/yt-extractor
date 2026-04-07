# yt-extractor

YouTube transcript extraction API. Fetch captions, timestamps, and metadata from any YouTube video.

## Quick Start

```bash
pip install -r requirements.txt
cp .env.example .env    # optionally configure proxy
python main.py
```

API runs at `http://localhost:8000`. Interactive docs at `http://localhost:8000/docs`.

## Endpoints

| Endpoint | Description |
|---|---|
| `POST /captions` | Get transcript in plain text, SRT, or VTT format |
| `POST /captions-structured` | Get transcript as timed segments |
| `POST /video-data` | Get title, author, and thumbnail |
| `POST /timestamps` | Get timestamped caption lines |
| `POST /languages` | List available transcript languages |
| `POST /batch` | Fetch multiple transcripts at once |
| `POST /search` | Full-text search across transcripts |
| `GET /health` | Service health and cache stats |

## Usage

```bash
# Plain text transcript
curl -X POST http://localhost:8000/captions \
  -H "Content-Type: application/json" \
  -d '{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}'

# SRT format with preferred language
curl -X POST http://localhost:8000/captions \
  -H "Content-Type: application/json" \
  -d '{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "languages": ["en"], "format": "srt"}'
```

## Configuration

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8000` | Server port |
| `HOST` | `0.0.0.0` | Server host |
| `CACHE_SIZE` | `500` | LRU transcript cache size |
| `MAX_CONCURRENT` | `20` | Max concurrent transcript fetches |
| `RETRY_ATTEMPTS` | `3` | Retry attempts on failure |
| `WEBSHARE_PROXY_USERNAME` | — | Optional proxy username |
| `WEBSHARE_PROXY_PASSWORD` | — | Optional proxy password |

## Project Structure

```
main.py          # API server and all endpoints
load_env.py      # Environment variable loader
requirements.txt # Dependencies
.env.example     # Configuration template
```
