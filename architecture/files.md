# Files the server keeps

`docker_mcp/backend/_storage.py` keeps them, `_archives.py` looks inside them, and `backend/files.py` is where they meet
Docker.  What a user can do with them is in the README, under "Files the server keeps".

## The rules

- **A tool never returns a file's contents to pass them on.** It saves the file and returns a reference: `f` and eight
  hex digits.  Only text read on purpose reaches the agent.
- **Looking saves nothing.**  `read` and `contents` of `container` take what they need from the archive as Docker sends
  it, and stop.  An agent asked about a stopped container may load only the tools that read, and gives up if the only
  way is to save a copy first.  Docker keeps every other call about a container waiting while it sends an archive of
  it, a stop among them, so they stop after ten seconds.  Docker Desktop, unlike Docker on Linux, reads on to the end
  even then, so calls about a container wait after the start of a large file is read.  Nothing here can end that.
- **The index is the only authority on what the server saved.**  A caller names a file by its reference or its exact
  path, and anything not in the index is refused, whatever is on disk.  A name never reaches the file system as a path.
- **Kept or temporary is decided once**, by whether `dest_dir` was given.  A kept file is the user's: it never expires,
  does not count, and nothing here deletes it.
- **The storage is the server's own, and holds only whole archives.**  Nothing gives a path into it, so no container
  mounts from it and a file can be deleted without asking any host.  A tar is what keeps a container's files as they
  were: links are records, owners are kept, and two names may differ only by case, whatever the disk under it does.
  So nothing is expanded there.  What Docker or the user is to have goes through `Storage.place` or a kept archive.
- **A caller gives a folder, and is told the path.**  A path to a file asks the caller to know what will be written: one
  given `app.conf` for a download would be a tar of that name.  So `dest_dir` is a folder, what goes in it is named here
  by `file_name` and `_archive_name`, and the result has the whole path.
- **A temporary archive is compressed**, with zstd, and `Storage.opened` gives it back as the tar it was.  A kept one is
  an ordinary tar, for whatever the user means to open it with.
- **A kept archive is checked before it is used**: its size, times and inode, and if those differ its SHA-256.
- **An archive is read and expanded as if its author were hostile.**  Expanding goes through Python's `data` filter,
  into a folder of its own that is renamed into place at the end, after its size and number of files have been judged.
  Files are written before symlinks, so none is written through one.
- **What cannot be written as it was is said, and the rest is written.**  A link whose target is in the archive is made
  to lead there; one whose target is not is left out.  Such links are usual and not hostile: most of `/etc/alternatives`
  leads to `/usr/bin`.  A name that leads outside the folder is not usual, and refuses the whole.
- **`expand` writes what `contents` lists**, as `upload` does.  So `/srv/app` gives the folder and `/srv/app/.` what is
  in it, which goes only in a folder that is new or empty: a number cannot keep loose files apart from what is there.
  They are moved into that folder one by one, not the folder replaced, since it may be mounted or somebody's working
  folder.
- **`extract` leaves no archive**, unless expanding it failed.  An agent does not use the one it would leave, and may not
  say that a copy of a file with a password in it is still there.
- **`keep` moves an archive, and does not copy it.**  A copy would leave the temporary one, to be deleted with
  another call or left without a word.  So the reference leads to the kept one from then on.
- **An upload is checked by reading it back** (`_uploads.py`), by SHA-256.  An agent that is not told looks for itself.
  What cannot be told, for want of time or for a link on the way, is said not to be checked, never to be wrong.
- **What leaves the storage is what arrived in it.**  The index has the SHA-256 of an archive as Docker sent it, taken
  before it is compressed or written, and all of it is read and compared before it is uploaded, expanded or kept.  A
  checksum taken only then would agree with a copy that was already damaged.  Docker gives none of its own, so nothing
  covers what it reads from the container before it is sent.
- **A log saved for a command is redacted before it is written** (`files.save_log`), unlike an archive: it holds what
  the result would have shown, and is read as that.
- **What is shown of a file is redacted by the host it came from**, known by its address, since another server may call
  it something else.  What is on disk is not redacted, and redaction is not access control:
  [REDACTION.md](../REDACTION.md).
- **The limit is on what is stored, compressed**, and is judged once a file's size is known.  While one is being saved
  the disk can hold up to that much more, so every write also stops before it leaves less than `LEAVE_FREE`.

- **`Storage.sweep` keeps it in order**, at startup, every hour and before each save.  It deletes what is due, what there
  is no more room for now that something else has filled the disk, and whatever in `files` no server put there, which
  `_OURS` tells by its name.  So a `files` folder that holds anything else and has no index is refused, and not taken
  over.  A reference to a kept file goes when the file has gone and its folder has not: without the folder it may be on
  a disk that is not mounted for now.
- **Nothing is refused for its name being taken.**  `_put` adds a number, and holds the index while it looks for one, so
  two servers saving under one name each keep their own.

## Several servers, and one that dies

Every server run by one user shares the folder, so each has to be right with another working at the same moment.

- The index is SQLite, and every change to it is one `BEGIN IMMEDIATE` transaction.  It is not in WAL mode, which needs
  shared memory that a network file system does not have.
- Never open the index with anything but `sqlite3`.  On POSIX, closing any descriptor on a file drops every lock this
  process holds on it, SQLite's included.
- A file is written under a temporary name, and is in the index only once it is whole.  What a server that was killed
  left behind has no entry, and goes once it is older than any save may take.

## Things found the hard way

- `tarfile` takes an archive cut off between two members for a whole one, so `count` looks for the zeros at the end.
- Docker names the members after the last part of the path asked for: `/etc/nginx` gives `nginx/...`, `/etc/nginx/.`
  gives `./...`, and a whole export has no first part at all.
- Docker copies into a container underneath what is mounted there in memory: a file put in `/dev/shm` or a `tmpfs` reads
  back as it was sent, and nothing in the container sees it.  So reading back proves nothing there, and an upload to
  such a folder is refused.
- Asking Docker for a path that is a link gives the link alone, with what it leads to beside it, so `download` asks
  again for that.
- `ZstdFile.fileno` is that of the compressed file, and `requests` takes a body's length from it before anything else
  but `len`.  An upload would be declared at its compressed size, so `Unpacked` has a length and no file number.
- Going back in a compressed archive means reading it again from the start.  So files are expanded in the order they are
  in, and a file that hard links share is read once.
- A disk that ignores case, as on macOS, writes `README` and `readme` to one file without a word.  Debian images have
  such pairs, and not all of them are the same file.

## Why not

- **Each distinct file stored once.**  Over whole exports of nine images it saved 32%, and 49% of three on one base,
  where compressing them saved 63% and 63%.  It would also mean taking every archive apart, putting it together again
  for each upload, and several servers agreeing which files are still wanted.
- **Expanded folders in the storage.**  A container could then mount one, so none could be deleted until every host had
  said that nothing used it, and one whose host was gone could never be.

## Adding a tool that saves a file

1. Save through `files.save` for an archive.  It takes the chunks as Docker sends them.
2. Return `Saved`, made with `saved` in `docker_mcp/objects/files.py`, and redact it by where it came from.
3. Take `dest_dir: DestDir = None`.  Its description is what tells a client how long a temporary file lasts.  One that
   writes only outside the storage takes `dest_dir: Elsewhere`, and has to be given it.
   `tests/test_tool_contract.py` fails for an action that has one of these and not the other.
4. Add the operation to `FILE_TOOLS` in `docker_mcp/redaction/wire.py` and to the list in `REDACTION.md`; a test holds
   them to each other.
