# Files the server keeps

`docker_mcp/backend/_storage.py` keeps them, `_archives.py` looks inside them, and `backend/files.py` is where they meet
Docker.  What a user can do with them is in the README, under "Files the server keeps".

## The rules

- **A tool never returns a file's contents to pass them on.** It saves the file and returns a reference: `f` and eight
  hex digits.  Only text read on purpose reaches the agent.
- **The index is the only authority on what the server saved.**  A caller names a file by its reference or its exact path,
  and anything not in the index is refused, whatever is on disk.  A name never reaches the file system as a path.
- **Kept or temporary is decided once**, by whether `dest_path` was given.  A kept file is the user's: it never expires,
  does not count, and nothing here deletes it.
- **A kept archive is checked before it is used**: its size, times and inode, and if those differ its SHA-256.
- **An archive is read and expanded as if its author were hostile.**  Expanding uses Python's `data` filter, into a folder
  of its own that is renamed into place at the end, after its size and number of files have been judged.  It is refused
  whole, naming the entry: a folder with something missing and nothing to say so is worse than none.
- **A folder is deleted only when every host says that nothing uses it.**  A host that does not answer, or that only the
  server that saved the folder had, may be using it, so it stays.  An archive is never mounted, so it is not asked about.
- **What is shown of a file is redacted by the host it came from**, known by its address, since another server may call
  it something else.  What is on disk is not redacted, and redaction is not access control:
  [REDACTION.md](../REDACTION.md).

- **The limit is on what is stored, and is judged once a file's size is known.**  While one is being saved or expanded the
  disk can hold up to that much more.

## Several servers, and one that dies

Every server run by one user shares the folder, so each has to be right with another working at the same moment.

- The index is SQLite, and every change to it is one `BEGIN IMMEDIATE` transaction.  It is not in WAL mode, which needs
  shared memory that a network file system does not have.
- Never open the index with anything but `sqlite3`.  On POSIX, closing any descriptor on a file drops every lock this
  process holds on it, SQLite's included.
- No host is asked anything inside a transaction, since one can take seconds to answer.  What was decided is checked
  again in the next transaction, as a file may have been used in between.
- A file is written under a temporary name, and is in the index only once it is whole.  What a server that was killed
  left behind has no entry, and goes once it is older than any save may take.

## Things found the hard way

- `tarfile` takes an archive cut off between two members for a whole one, so `count` looks for the zeros at the end.
- Docker names the members after the last part of the path asked for: `/etc/nginx` gives `nginx/...`, `/etc/nginx/.`
  gives `./...`, and a whole export has no first part at all.
- Asking Docker for a path that is a link gives the link alone, with what it leads to beside it, so `download` asks
  again for that.
- The `data` filter refuses a link to an absolute path, and nearly every image has some, so a whole export cannot be
  expanded.  It can be read and uploaded.
- A disk that ignores case, as on macOS, writes `README` and `readme` to one file without a word.
- Docker Desktop reports a mount under `/host_mnt`, so a folder in use is recognised by its reference, which is in its
  path, and not by the whole path.

## Adding a tool that saves a file

1. Save through `files.save` for an archive.  It takes the chunks as Docker sends them.
2. Return `Saved`, made with `saved` in `docker_mcp/objects/files.py`, and redact it by where it came from.
3. Take `dest_path: DestPath = None`.  Its description is what tells a client how long a temporary file lasts.
   `tests/test_tool_contract.py` fails for an action that has one of these and not the other.
4. Add the operation to `FILE_TOOLS` in `docker_mcp/redaction/wire.py` and to the list in `REDACTION.md`; a test holds
   them to each other.
