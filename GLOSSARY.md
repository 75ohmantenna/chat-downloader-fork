# Chat capture

A chat capture collects records from a live stream or replay. One capture can
produce several outputs.

## Language

### Output group

The destinations selected together for a chat record. A group can include
both raw JSONL and formatted TXT outputs.

### Output activation

The point when a pending file in an **output group** becomes ready for
records. Overwrite clears the previous contents at activation. Append may
repair the final line.

### Capture evidence

The file identity and accepted bytes that tie an output to a capture. On
resume, the evidence also includes the verified bytes that preceded
**output activation**.

### Capture inspection

A check of captured records and, when available, the provider’s run counters.
The report gives the count and first affected line for each record issue
without including message bodies or identifiers.

### Record recovery

An attempt to return each file in an **output group** to its length before
a failed record. That length includes any changes made at **output activation**.

### Generated output

A destination whose name includes a substituted chat title or video ID.
It needs a new file even when another name in the **output group** refers
to the same destination.
