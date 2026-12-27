# MCP server guide

`chat_downloader_mcp` lets an AI client read public YouTube, Twitch and Kick chat
and analyze chat captures on your disk. The client starts it on your computer and
talks to it over standard input and output, as the
[Model Context Protocol](https://modelcontextprotocol.io) defines for local
servers. It opens no port, runs no background service, calls no AI model and
needs no key. It returns data, and your client does the summarizing.

The server is optional. It comes with the `[mcp]` extra of the package and needs
Linux, including WSL 2 on Windows. On any other system the command exits with
status 1 and says so. The `chat_downloader` command works there as before.

- [Install](#install)
- [Set up a client](#set-up-a-client)
- [Archives](#archives)
- [Tools](#tools)
- [Read a result](#read-a-result)
- [Limits](#limits)
- [Privacy and safety](#privacy-and-safety)
- [Known limits](#known-limits)
- [Troubleshooting](#troubleshooting)

## Install

`<tag>` in these commands is a placeholder. Replace it with a release tag that
includes the extra. The first one is v2.10.0. The current `[mcp]` extra requires
version 2.2.0 or later in the 2.x series of the MCP Python SDK.

With uv:

```bash
uv tool install 'chat-downloader[mcp] @ git+https://github.com/75ohmantenna/chat-downloader-fork.git@<tag>'
```

With pipx:

```bash
pipx install 'chat-downloader[mcp] @ git+https://github.com/75ohmantenna/chat-downloader-fork.git@<tag>'
```

Both install the `chat_downloader` command as well. If you already have it
without the extra, add `--force` to replace the installation:

```bash
uv tool install --force 'chat-downloader[mcp] @ git+https://github.com/75ohmantenna/chat-downloader-fork.git@<tag>'
pipx install --force 'chat-downloader[mcp] @ git+https://github.com/75ohmantenna/chat-downloader-fork.git@<tag>'
```

Use the same commands with a newer tag to upgrade. `uv tool upgrade` and
`pipx upgrade` stay at the tag that you installed, because the tag is part of the
requirement.

A client can also start the server without an installation. `uvx` then creates the
environment:

```bash
uvx --from 'chat-downloader[mcp] @ git+https://github.com/75ohmantenna/chat-downloader-fork.git@<tag>' chat_downloader_mcp
```

Put this command in the place of `chat_downloader_mcp` when you set up a client. In a
configuration file, `uvx` is the `command`, and the other words are the first entries
of `args`. The first start downloads the package, which can take longer than a client
waits. Run the command once in a terminal first, with `< /dev/null` at the end.

Check an installation:

```bash
chat_downloader_mcp --version
chat_downloader_mcp < /dev/null
command -v chat_downloader_mcp
```

The first command prints the version of the package and works without the extra too.
The second one starts the server with an empty input. If the server is ready, it ends
at once with status 0 and prints nothing. Otherwise it says what is missing. Add your
`--archive` options to check the archives as well.

To remove it, run `uv tool uninstall chat-downloader` or
`pipx uninstall chat-downloader`. This removes `chat_downloader` too. If you want to
keep that command, install the package again afterwards without `[mcp]`, as the
[README](../README.md#installation) shows. Uninstall first also if you use
`--force`, because `pipx install --force` leaves the MCP SDK in place.

## Set up a client

Installing the package changes no client configuration. Each client needs one
entry that names the command. The examples call the server `chat` and give it one
archive. Leave out `--archive` and its path if you only want the online tools.

The entry contains the full path of each archive. A project file such as
`.mcp.json` is often shared or committed, and the path with it. Use an entry in your
home directory for paths that should stay private.

Use absolute paths for archives, because clients start the server in different
directories. If a client does not find the command, replace
`chat_downloader_mcp` by the path that `command -v chat_downloader_mcp` prints.

### Codex

Add the server to your user configuration:

```bash
codex mcp add chat -- chat_downloader_mcp --archive /home/you/captures/stream.jsonl
```

This writes to `~/.codex/config.toml`. The entry looks like this, and you can also
write it yourself:

```toml
[mcp_servers.chat]
command = "chat_downloader_mcp"
args = ["--archive", "/home/you/captures/stream.jsonl"]
tool_timeout_sec = 310
```

Codex stops waiting for a tool after 60 seconds by default. A longer sample or
scan needs `tool_timeout_sec`, which `codex mcp add` does not set. The longest
call takes 300 seconds. For the start of a server Codex waits 10 seconds, and
`startup_timeout_sec` changes this.

| Scope | File |
| --- | --- |
| All your projects | `~/.codex/config.toml` |
| One project | `.codex/config.toml` in the project. Codex reads it only in projects that you trust |

`codex mcp add` always writes to the user file. For a project, write the entry
yourself.

```bash
codex mcp list
codex mcp get chat
codex mcp remove chat
```

`/mcp` inside a session shows the server and its tools. `codex mcp remove` edits
the user file. Delete a project entry by hand.

### Claude Code

```bash
claude mcp add --transport stdio --scope user chat -- chat_downloader_mcp --archive /home/you/captures/stream.jsonl
```

| Scope | File | Used in |
| --- | --- | --- |
| `local` (default) | `~/.claude.json` | The current project, only for you |
| `project` | `.mcp.json` in the project | The current project, for everyone who has the file |
| `user` | `~/.claude.json` | All your projects |

A project entry has this form. Claude Code asks for your approval before it uses
one in an interactive session.

```json
{
  "mcpServers": {
    "chat": {
      "type": "stdio",
      "command": "chat_downloader_mcp",
      "args": ["--archive", "/home/you/captures/stream.jsonl"]
    }
  }
}
```

```bash
claude mcp list
claude mcp get chat
claude mcp remove chat --scope user
```

`/mcp` inside a session shows the state of the server. Name the scope that you
used when you remove it. Claude Code waits 30 seconds for a server to start. The
environment variable `MCP_TIMEOUT` changes this, in milliseconds.

### Oh My Pi

Inside an OMP session:

```text
/mcp add chat --scope project -- chat_downloader_mcp --archive /home/you/captures/stream.jsonl
```

| Scope | File |
| --- | --- |
| `project` (default) | `.omp/mcp.json` in the project |
| `user` | `~/.omp/agent/mcp.json`, or `~/.omp/profiles/<name>/agent/mcp.json` in a named profile |

Both files have this form:

```json
{
  "$schema": "https://raw.githubusercontent.com/can1357/oh-my-pi/main/packages/coding-agent/src/config/mcp-schema.json",
  "mcpServers": {
    "chat": {
      "type": "stdio",
      "command": "chat_downloader_mcp",
      "args": ["--archive", "/home/you/captures/stream.jsonl"]
    }
  }
}
```

After you edit a file, run `/mcp reload`. These commands check and remove the
server:

```text
/mcp list
/mcp test chat
/mcp remove chat --scope project
```

OMP also reads project files of other clients, such as `.codex/config.toml` and
`.mcp.json`. If one of them has an entry for this server, that entry takes effect
after `/mcp remove`, together with its archives. Check `/mcp list` after a removal.
`/mcp disable chat` turns such an entry off in OMP without a change to the other file.

OMP can stop a server that nobody used for some minutes and start it again for
the next call. Archive cursors from before are then refused, and the scan has to
start again without one.

## Archives

`analyze_archive` reads only the files that you name with `--archive` when the
server starts. Repeat the option for more files:

```bash
chat_downloader_mcp --archive /home/you/captures/first.jsonl --archive /home/you/captures/second.jsonl
```

Files that `chat_downloader --output chat.jsonl` wrote are the intended input. The
server opens each file once, at the start, and keeps it open for reading. Tool
arguments, results and errors contain the file name at most, never the path. The
client's own configuration has the full path. No tool can ask for another path or
list a directory.

The server refuses to start if a file does not meet all of these conditions:

- It is a regular file whose name ends in `.jsonl`, with a single hard link.
- Its name has no control characters and none that change the text direction.
- No part of the path is a symbolic link or `..`.
- Every directory above it belongs to you or root, and nobody else can write to
  it. Your private primary group, with you as its only member, may have write access
  if the directory has no extended access control list. An entry of yours in a
  directory such as `/tmp` is fine too.
- No other archive has the same name, ignoring case. At most 32 archives are
  possible.

These rules make sure that no other user of the computer can swap the file for
another one. `chat_downloader_mcp: archive 2 refused: ...` on standard error names
the archive by its position on the command line and gives the reason.

On WSL 2, keep archives in the Linux file system, for example in your home
directory. By default, WSL shows every directory on a Windows drive such as `/mnt/c`
that you can write to as writable for all users. The server therefore refuses
archives in it.

Data that another process appends to an open archive is visible to later calls.
If you replace the file by a new one, restart the server.

## Tools

All tools only read. Your client also receives their complete schemas.

| Tool | What it does |
| --- | --- |
| `get_chat` | Returns the first messages of a stream, recording or clip |
| `search_chat` | Finds messages by literal keyword, by author, or by both |
| `get_chat_stats` | Counts messages by type, author and time interval |
| `get_stream_info` | Returns metadata and no messages. Unknown fields are null and listed in `unknown`. For a YouTube channel use the URL of a video, or the one that ends in `/live`, see [Read a result](#read-a-result) |
| `monitor_chat` | Collects new messages of a live chat for a limited time |
| `analyze_archive` | Filters, searches and counts a local archive without network access and lists its busiest intervals |

### URLs

The five online tools accept public `https` URLs of these kinds. The one exception is
`monitor_chat`, which refuses clips because they are never live.

| Site | Accepted |
| --- | --- |
| YouTube | `/watch?v=`, `/live/`, `/shorts/`, `youtu.be/`, `/clip/`, channels by `/@name`, `/channel/`, `/c/` and `/user/`, also with `/live` at the end for the live stream of the channel |
| Twitch | Channels, `/videos/`, and clips on `clips.twitch.tv` or below a channel |
| Kick | Channels, `/videos/` and `/clips/` below a channel |

The server builds a new URL from the identifier and drops everything else, such as
tracking parameters and time marks. It refuses playlists, embedded players, other
sites, ports, credentials and escaped characters.

### Arguments

| Argument | Tools | Meaning |
| --- | --- | --- |
| `url` | All online tools | See above |
| `start_time`, `end_time` | `get_chat`, `search_chat`, `get_chat_stats` | Replay window in seconds from the start of the recording or clip. Twitch and Kick channels accept none, and YouTube ignores one for live chat |
| `message_types` | All but `get_stream_info` | Provider types such as `text_message`. The default is all types |
| `message_groups` | `get_chat`, `search_chat`, `get_chat_stats`, `monitor_chat` | Provider groups such as `messages`. Use either types or groups |
| `max_messages` | `get_chat`, `monitor_chat`, `analyze_archive` | Messages to return. `analyze_archive` accepts 0 for statistics only |
| `keyword` | `search_chat`, `analyze_archive` | Literal text, ignoring case. It is never a pattern |
| `author` | `search_chat`, `analyze_archive` | The whole name, display name or ID, ignoring case |
| `max_matches` | `search_chat` | Matches to return |
| `max_scan` | `get_chat`, `search_chat`, `get_chat_stats` | Stop after this many messages from the provider |
| `bucket_seconds` | `get_chat_stats`, `analyze_archive` | Smallest activity interval. The width doubles until the result fits |
| `duration_seconds` | `monitor_chat` | Length of the sample, counted from the live connection |
| `timeout_seconds` | All but `monitor_chat` | Total time, including setup and retries |
| `archive` | `analyze_archive` | File name of an archive |
| `start_offset`, `end_offset` | `analyze_archive` | Window in seconds, compared with the offsets of messages |
| `start_timestamp`, `end_timestamp` | `analyze_archive` | Window as ISO 8601 times with a UTC offset, such as `2026-05-01T12:00:00Z` or `2026-05-01T14:00+02:00`, with at most six decimals |
| `peak_count` | `analyze_archive` | Number of busiest intervals to list |
| `max_records` | `analyze_archive` | Lines to read before the call returns a cursor |
| `cursor` | `analyze_archive` | `next_cursor` of an earlier call |

`monitor_chat` has no timeout argument. It has to be connected 30 seconds after
the call began. Then the duration follows, and up to 5 more seconds.

### Examples

You normally ask your client in your own words, for example "What did chat talk
about most in stream.jsonl?" These are arguments that a client could then send.

The first messages of the second minute of a recording, with `get_chat`:

```json
{"url": "https://www.youtube.com/watch?v=97w16cYskVI", "start_time": 60, "end_time": 120, "max_messages": 20}
```

Up to 50 messages of one author that contain a word, with `search_chat`:

```json
{"url": "https://www.twitch.tv/videos/87136772", "keyword": "gg", "author": "somebody", "max_scan": 20000, "timeout_seconds": 120}
```

Activity in intervals of five minutes, with `get_chat_stats`:

```json
{"url": "https://www.twitch.tv/videos/87136772", "bucket_seconds": 300, "max_scan": 50000, "timeout_seconds": 300}
```

Metadata, with `get_stream_info`:

```json
{"url": "https://kick.com/somechannel"}
```

One minute of live chat, or less if 100 messages arrive earlier, with `monitor_chat`:

```json
{"url": "https://www.twitch.tv/somechannel", "duration_seconds": 60, "max_messages": 100, "message_types": ["text_message"]}
```

Statistics and the ten busiest intervals of an archive, with `analyze_archive`:

```json
{"archive": "stream.jsonl", "bucket_seconds": 60, "peak_count": 10, "max_messages": 0}
```

`bucket_seconds` in a request is the smallest width of an interval. The width
doubles if there are too many intervals. `activity.bucket_seconds` and
`peaks.bucket_seconds` in the result name the width that was used, and the two can
differ.

The first 100 messages of a peak that starts at 5400 and is 60 seconds wide:

```json
{"archive": "stream.jsonl", "start_offset": 5400, "end_offset": 5460, "max_messages": 100}
```

A window includes its end, but an interval does not. A message at exactly 5460 is in
this result, although it belongs to the next interval.

### Large archives

One call reads up to `max_records` lines, 500,000 by default. If the archive has
more, `stop_reason` names the limit that ended the call, such as `scan_limit` or
`deadline`, and `next_cursor` continues behind the last counted record. Send it with
the same filters. Each call reports only the records that it read itself, so the
client adds up the numbers in `counts`. These parts of a result need more care:

- `unique_authors` cannot be added up, because an author can appear in several
  parts. `top_authors` and `types` list only some entries of each part.
- `untimed`, `activity` and `peaks` depend on `time_basis`. Each call chooses the
  kind of time that more of its own messages have. If the calls chose different
  ones, do not combine these values.
- `record_loss` stays true in all later calls of a series after one of them has lost a
  record, and `partial` with it.
- The width of the intervals can differ between calls, and one interval can be split
  between two of them. The busiest intervals of the parts are then not always those
  of the whole archive.

On one development machine a scan read 7,000 to 11,000 short records per second. The
default timeout of 45 seconds then covers about 300,000 of them or more.

`next_cursor` is always present. After `completed` it finds only records that were
appended later. If more messages match than `max_messages`, the cursor does not
lead to the remaining ones, because the scan went on for the statistics. Narrow the
window or lower `max_records` to see them.

A call that runs out of memory can fail with `resource_limit`. It then returns no
counts and no cursor. Repeat it with the cursor that you sent before and a lower
`max_records`.

A cursor belongs to one archive and one run of the server. After a restart, begin
again without one.

## Read a result

Every result has these fields, except that `get_stream_info` returns no `counts`.
Tool-specific fields follow in the schemas.

| Field | Meaning |
| --- | --- |
| `untrusted_content` | Always true. Chat text, names and titles come from strangers |
| `stop_reason` | Why the call ended, see below |
| `partial` | True if the source had more than this call covered, or if input was lost |
| `record_loss` | Input was dropped, was unreadable, or may have been missed during a reconnect |
| `truncation` | Parts that were shortened so that the result fits into one response |
| `scope` | The URL or the part of the archive that this call covered |
| `counts` | `scanned` messages before your filters, `matched` after them, and `returned`. `untimed` counts matched messages without an offset or, if more of them have a timestamp, without a timestamp. Online tools add `upstream_records`, which the provider sent. `malformed_fields` counts single fields with an unusable value, so one message can add several. `analyze_archive` adds the lines that it could not use as `malformed`, `non_object` and `oversized`, and as `changed` a line that went on after an earlier call had counted it |

| `stop_reason` | Meaning |
| --- | --- |
| `completed` | The recording or archive ended, or `get_stream_info` read the metadata |
| `message_limit`, `match_limit`, `scan_limit` | A limit from the arguments was reached |
| `byte_limit` | One archive call read its maximum number of bytes |
| `resource_limit` | A fixed ceiling for provider input or memory was reached |
| `deadline` | The timeout was reached. The result holds what arrived until then |
| `duration_reached` | A live sample ran for its full duration |
| `stream_ended` | The live chat ended |
| `replay_not_final` | The stream has ended, but its recording is not final yet |
| `replay_unavailable` | The clip belongs to a stream without a recording, for example because it is still live. Its metadata is available |
| `incomplete_history`, `pagination_stalled` | The provider stopped before the end of the recording |
| `not_live` | `monitor_chat` found a stream that is not live |
| `not_connected` | `monitor_chat` was not connected 30 seconds after the call began |
| `discovery_unresolved` | A YouTube channel had no live stream within 30 seconds |
| `provider_error` | The provider failed after the first messages |
| `unfinished_record` | The archive ends inside a record. Try the cursor again after the writer has finished it |
| `archive_changed` | The archive became shorter during the call |
| `read_error` | The operating system could not read the archive |

A call that has nothing to return fails with a code and a fixed text:
`archive_changed`, `busy`, `deadline`, `internal_error`, `invalid_arguments`,
`invalid_cursor`, `provider_error`, `resource_limit`, `unknown_archive`,
`unknown_message_type`, `unsupported_url` or `worker_failed`. The texts never
repeat your input or what a provider said.

Times in messages are `offset`, in seconds from the start of the recording or
clip, and `timestamp`, in ISO 8601 with UTC. Live chat has no recording yet, so
the online tools return its messages without an `offset`. An archive keeps the
offsets that it contains. In a capture of live YouTube chat they count from the start
of the capture. Statistics use whichever of the two covers more
messages and name it in `time_basis`. Messages without a time on this basis count
as `untimed` in `counts`. Both times of a message can be bounds of an archive
window, and the window then includes that message.

`window` shows what the provider applied, and its own `time_basis` says whether it
counts from the recording or the clip. For YouTube clips it counts from the
recording, although the messages count from the clip. `started_at` in `stream` is
the start of the stream or recording. For a Kick clip it is the start of the clip.
Twitch does not provide it. `window` is null if the call ended before its setup was
complete, and for a clip without a recording.

`stream` is null if the call ended before it found a stream, for example during the
search for the live stream of a YouTube channel. `get_stream_info` does not search. For
the URL of a YouTube channel its `stream` is therefore null. If the URL ends in
`/live`, it leads to one video, and the call fails with `provider_error` if there is
none.

`top_authors` ranks the authors that the call tracked. If
`untracked_author_messages` is not 0, a more active author can be missing. Use a
smaller window to rank all of them. Different authors can have the same name.

`types` lists types that you can also use as a filter. Messages without a type, with
one that no filter accepts, or with one that is not listed count in `other_types`.
The filters of the online tools do not accept types that are new at the provider. In
an archive, a filter accepts any type of up to 80 characters. If the server replaces
characters of a type, such as a line break, `types` does not list it, because the
shown name would not select it. A call tracks the first 200 types that it meets.
With more, `other_types` can hide one that is more frequent than those in the list.

`monitor_chat` adds two fields. `observed_seconds` is the time that the sample was
connected, without gaps. `before_observation` counts messages that the server left
out because they arrived before the provider confirmed the connection, at the
start or after a reconnect.

In `analyze_archive`, `scope.size_bytes` is null if the call ended before it could
read the size of the file.

## Limits

The values are fixed in `chat_downloader/mcp_server/limits.py`. A test compares
this table with them.

| Limit | Value | Applies to |
| --- | --- | --- |
| `NETWORK_SLOTS` | 3 | Online calls at the same time. Another one fails with `busy` |
| `ARCHIVE_SLOTS` | 1 | Archive calls at the same time |
| `MIN_TIMEOUT_SECONDS` | 5 s | Smallest `timeout_seconds` |
| `MAX_TIMEOUT_SECONDS` | 300 s | Largest `timeout_seconds` |
| `DEFAULT_TIMEOUT_SECONDS` | 30 s | Default for online tools |
| `DEFAULT_ARCHIVE_TIMEOUT_SECONDS` | 45 s | Default for `analyze_archive` |
| `STOP_RESERVE_SECONDS` | 2 s | Work stops this long before the timeout, which leaves time to prepare the reply. A client that does not read its input can still delay the delivery |
| `REPLY_RESERVE_SECONDS` | 0.5 s | Last moment before the timeout at which a result is accepted |
| `CLEANUP_SECONDS` | 10 s | Time to close a chat and its connections before the process of a call is ended |
| `REAP_SECONDS` | 2 s | Extra time to collect ended processes when the server exits |
| `SETTLE_SECONDS` | 1 s | A reply waits at most this long for its slot to become free |
| `CHILD_STARTUP_SECONDS` | 15 s | Start of the process that runs a call |
| `CHILD_ADDRESS_SPACE_BYTES` | 512 MiB | Memory of one call, enforced by the kernel |
| `CHILD_RESIDENT_BYTES` | 256 MiB | Memory in use at which a call ends early with what it has. The process checks this about every 50 ms, so a sudden rise can pass it. The limit above still holds |
| `CHILD_RESULT_BYTES` | 1 MiB | Result of one call before it is shortened |
| `MAX_UPSTREAM_RECORDS` | 100,000 | Records from a provider per call, before filters |
| `MAX_RECEIVED_BYTES` | 128 MiB | Data from a provider per call |
| `MAX_BODY_BYTES` | 8 MiB | One HTTP response |
| `MAX_REPLAY_BYTES` | 32 MiB | Kick replay data that is held for sorting |
| `CONNECT_TIMEOUT_SECONDS` | 10 s | One connection attempt |
| `READ_TIMEOUT_SECONDS` | 15 s | One wait for provider data |
| `MAX_ATTEMPTS` | 3 | Attempts per provider request |
| `DEFAULT_MESSAGES` | 50 | Default `max_messages` and `max_matches` |
| `DEFAULT_ARCHIVE_MESSAGES` | 20 | Default `max_messages` for `analyze_archive` |
| `MAX_MESSAGES` | 200 | Largest `max_messages` and `max_matches` |
| `DEFAULT_SCAN` | 5,000 | Default `max_scan` |
| `MAX_SCAN` | 50,000 | Largest `max_scan` |
| `MAX_QUERY_CHARS` | 200 | Characters of `keyword` and `author` |
| `MAX_TYPE_FILTERS` | 40 | Entries of `message_types` or `message_groups` |
| `DEFAULT_BUCKET_SECONDS` | 60 s | Default `bucket_seconds` |
| `MAX_BUCKET_SECONDS` | 86,400 s | Largest `bucket_seconds`, one day |
| `MAX_OFFSET_SECONDS` | 315,360,000 s | Largest offset, ten years. A larger one counts as missing and as a malformed field |
| `DEFAULT_DURATION_SECONDS` | 20 s | Default `duration_seconds` |
| `MAX_DURATION_SECONDS` | 240 s | Largest `duration_seconds` |
| `MONITOR_SETUP_SECONDS` | 30 s | Time to find and join a live chat |
| `MONITOR_MARGIN_SECONDS` | 5 s | Time to end a sample |
| `MAX_ARCHIVES` | 32 | Archives per server |
| `MAX_ARCHIVE_RECORD_BYTES` | 2 MiB | One archive line. Longer ones are skipped and counted as `oversized` |
| `MAX_ARCHIVE_CALL_BYTES` | 4 GiB | Archive data per call. The last record can go past it |
| `ARCHIVE_SKIP_BYTES` | 1 MiB | Step size when a line is skipped |
| `DEFAULT_ARCHIVE_RECORDS` | 500,000 | Default `max_records` |
| `MAX_ARCHIVE_RECORDS` | 5,000,000 | Largest `max_records` |
| `DEFAULT_PEAKS` | 5 | Default `peak_count` |
| `MAX_TRACKED_AUTHORS` | 50,000 | Different authors that one call counts. With more, `unique_authors_is_minimum` is true and `untracked_author_messages` counts the messages of the others |
| `MAX_TRACKED_TYPES` | 200 | Different message types that one call counts |
| `MAX_TRACKED_BUCKETS` | 10,000 | Activity intervals before their width doubles |
| `MAX_FRAME_BYTES` | 64 KiB | One response, including its text form |
| `MAX_TEXT_CHARS` | 500 | Characters of one message. A longer one ends with `…`, and `text_cut` is true |
| `MAX_NAME_CHARS` | 80 | Characters of names and types. A longer one ends with `…`. A longer type also matches no filter and counts in `other_types` |
| `MAX_ID_CHARS` | 200 | Characters of the ID of a stream. A longer one is reported as unknown |
| `MAX_TITLE_CHARS` | 200 | Characters of a title. A longer one ends with `…` |
| `MAX_LISTED_AUTHORS` | 10 | Listed authors |
| `MAX_LISTED_TYPES` | 40 | Listed types |
| `MAX_LISTED_BUCKETS` | 60 | Listed activity intervals |
| `MAX_PEAKS` | 10 | Largest `peak_count` |
| `MAX_LINE_BYTES` | 256 KiB | One line from the client. A longer one ends the session |
| `MAX_PENDING_REQUESTS` | 64 | Requests from the client without a reply |
| `MAX_REQUEST_ID_CHARS` | 128 | Characters of a request ID |

On one development machine, a scan of 200,000 short records used 35 MiB, and calls
for recordings on YouTube and Twitch used 43 to 60 MiB.

If a result is too large for one response, the server first drops messages from
the end, then merges activity intervals, then shortens the lists of authors, types
and peaks, and last the title. `truncation` names every part that was shortened.
The counts stay complete. Ask for fewer messages or a smaller window to see all of
them.

## Privacy and safety

- The online tools contact the provider from your computer, like
  `chat_downloader` does, and the provider sees your IP address. `analyze_archive`
  contacts nobody.
- Results go to your client, which usually sends them to an AI service. Add only
  archives whose content you want to share with that service.
- The server neither sends nor stores cookies, and it does not log in. No tool
  accepts headers, cookies, proxies, file paths or commands.
- The server ignores proxy settings and `CHAT_DOWNLOADER_*` variables from the
  environment. If you can only reach the internet through a proxy, the online
  tools do not work.
- The server writes no capture, cache or log file. Replay data stays in memory.
  Python itself may write its usual bytecode files for the installed package.
- Chat text is written by strangers and can contain instructions for an AI. The
  server marks every result as untrusted and tells the client to treat chat as
  data. It cannot stop a model from following such text. Be careful with clients
  that may act without asking you.
- Control characters, invisible tag characters and characters that change the
  text direction are replaced. Line breaks and tabs become spaces.
- Errors and events on standard error have fixed texts. They never repeat a URL that
  you passed, a path, chat text or a provider message. If a client does not read them,
  further events are dropped.
- Each call runs in its own process with a memory limit. When a call ends or is
  cancelled, the process closes the chat and then the downloader. If that takes more
  than 10 seconds, the server ends the process, which closes its connections.

## Known limits

- The server needs Linux. The safe way to open archives, the memory limit and the
  process supervision use Linux features.
- Providers answer without cookies today. If one starts to require them, its calls
  fail with `provider_error`.
- Twitch and Kick cannot rewind a live chat, so the online tools see only messages
  that arrive during the call, plus the recent messages that Kick provides.
  `monitor_chat` leaves those out.
- `get_chat` starts at the beginning of the recording or window. Use `start_time`
  to reach a later part.
- Kick replay pages arrive newest first, and the window has to be complete before
  the first message can be returned. Choose short windows. A window that reaches a
  ceiling returns no messages.
- A Twitch clip that does not name its position in a recording is read as the
  whole recording. `window.time_basis` is then `recording`, and the offsets count
  from the start of the recording.
- `monitor_chat` marks a sample as partial if the connection was interrupted or if
  a message was still on its way when the time was over. On YouTube this happens
  often, because a request is usually under way.
- When a call reads a YouTube chat to its end, the last event can have the type
  `chat_ended` and no text. A window or a type filter can leave it out.
- A call that is stuck in the operating system, for example in a file read from a
  network drive that no longer answers, keeps its slot until the system call
  returns. Other calls go on.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| "The MCP server needs the optional MCP SDK" | The package was installed without the extra. Use the command that the message shows |
| "The MCP server runs on Linux only" | Use WSL 2 on Windows. Other systems are not supported |
| "archive 1 refused" | The rest of the line names the condition under [Archives](#archives) that the file does not meet |
| "invalid arguments; see --help" | The command line has an unknown option |
| The client does not find the command | Use the absolute path from `command -v chat_downloader_mcp` in the client's entry |
| The client gives up before the tool answers | Raise the tool timeout of the client above `timeout_seconds`. In Codex it is `tool_timeout_sec` |
| `busy` | Wait for a running call. Three online calls and one archive call can run at the same time |
| `provider_error` | Open the URL in a browser. The stream may be private, deleted or without a chat. `chat_downloader --logging debug` shows details |
| `invalid_cursor` | The server was restarted, or the cursor belongs to another archive. Start again without it |
| A result has fewer messages than expected | Look at `stop_reason` and `truncation` |
