# Piazza MCP Server

An MCP (Model Context Protocol) server that lets AI agents (Antigravity, Claude Code, etc.) interact with Piazza: list courses, read and search posts with full nested replies/answers, inspect course info and syllabi, and list or download course resources and post attachments.

## Prerequisites

- Python 3.10+
- A Piazza account

## Installation

1. Clone this repository:
   ```bash
   git clone https://github.com/htenlik/piazza-mcp.git
   cd piazza-mcp
   ```

2. Create a virtual environment and install dependencies:
   ```bash
   python3 -m venv env

   # macOS/Linux
   source env/bin/activate

   # Windows
   env\Scripts\activate

   pip install -r requirements.txt
   ```

## Configuration

### Finding Your Course ID

1. Log in to Piazza in your browser and open your course.
2. Check the URL: `https://piazza.com/class/<course_id>` (the segment after `/class/` is your course ID).
3. You can also leave `PIAZZA_COURSES` empty — `list_courses` automatically discovers all courses enrolled on your Piazza account.

### MCP Configuration Example

Add to your MCP config (`~/.gemini/config/mcp_config.json` for Antigravity, or `.mcp.json` for Claude Code):

```json
{
  "mcpServers": {
    "piazza": {
      "command": "/path/to/piazza-mcp/env/bin/python",
      "args": ["/path/to/piazza-mcp/main.py"],
      "env": {
        "PIAZZA_EMAIL": "your-email@example.com",
        "PIAZZA_PASSWORD": "your-piazza-password",
        "PIAZZA_COURSES": "{\"course_id_1\":\"Course Name 1\"}"
      }
    }
  }
}
```

### Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `PIAZZA_EMAIL` | Yes | Your Piazza account email |
| `PIAZZA_PASSWORD` | Yes | Your Piazza account password |
| `PIAZZA_COURSES` | No | Optional JSON object mapping course IDs to custom display names |
| `PIAZZA_DOWNLOAD_DIR` | No | Default local directory for downloaded files (defaults to `~/Downloads/piazza`) |

## Available Tools

| Tool | Description |
|------|-------------|
| `list_courses(include_enrolled=True)` | Lists courses from `PIAZZA_COURSES` merged with all enrolled classes on your Piazza account. |
| `get_course_info(course_id)` | Returns course metadata: name, course number, term, school, description, syllabus filename, folders, instructors, office hours, and resource sections. |
| `fetch_posts(course_id, n=10, folder=None)` | Fetches recent posts (optionally filtered by folder) with instructor answers, student answers, followups, and nested feedback replies. |
| `get_post(course_id, post_id)` | Fetches a single post by post number (e.g. `13`) or content ID with full nested replies. |
| `search_posts(course_id, query)` | Searches course posts by keyword and returns matching summaries. |
| `list_resources(course_id, section=None)` | Lists all course resources (files and external links) grouped by section, plus syllabus metadata. |
| `get_syllabus(course_id, download=False, output_dir=None)` | Retrieves syllabus metadata and presigned download URL, optionally downloading the file locally. |
| `download_resource(course_id, resource_id, output_dir=None)` | Downloads a Piazza-hosted resource file locally and returns its saved path. |
| `download_post_attachment(course_id, url, output_dir=None, filename=None)` | Downloads an attachment linked inside a Piazza post (e.g. `/redirect/s3?...`) using your authenticated Piazza session. |
