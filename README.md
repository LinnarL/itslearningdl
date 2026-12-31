# ItslearningDL.go

This Application downloads all file resources that a student has access to from the [Itslearning](https://itslearning.com/global/) learning platform, and stores them on the local disk, retaining the original file structure.

## Setup

To build this project into an executable binary, make sure you have Golang installed and run

```
go build
```

Then create a `.env` file in the same directory as the binary and set your itslearning credentials

```
# Your itslearning username
ITSLEARNING_USERNAME=
# Your itslearning password
ITSLEARNING_PASSWORD=
# The itslearning instance to use
# ex. https://berlin.itslearning.com
ITSLEARNING_INSTANCE=
```

And run the applcation by executing the binary

```
./itslearningdl
```

If everything was successful, the program will now create an `out` folder and save all downloaded files into it.

## SSO login

If your school logs in through SSO, leave `ITSLEARNING_USERNAME` and `ITSLEARNING_PASSWORD` empty (or pass `-sso`).
The login page opens in your browser. After you sign in, the browser asks to open "Itslearning Login". Click Open and the download continues in the terminal.
On macOS a small helper app for the `itsl-itslearning://` link is installed in `~/Library/Application Support/itslearningdl/`. On Windows the program registers itself (per user, no admin needed) as the handler for that link, so the browser hands the login straight back to it. On other systems, paste the redirect URL into the terminal.
The login is saved in `.itslearning-token.json`, so you only need to sign in again when it expires.

## Sorted library

`./itslearningdl` saves files only. These scripts (run with [uv](https://docs.astral.sh/uv/)) add links, pages, plans,
announcements, assignment texts and hand-ins, and sort everything by course without duplicates:

```bash
./itslearningdl -sso             # log in and download files
uv run library_fetch.py          # fetch the rest (run again to resume or retry)
uv run library_build.py --links  # list the links worth saving
uv run library_links.py          # save videos, documents and web pages behind them (about 15 GB, run again to resume)
uv run library_build.py          # build library/ and library/Overview.xlsx
```

The result is one folder per course, with the files directly in a folder per type:

```
library/Overview.xlsx
library/2021 HT - Geografi I/Course notes.html
library/2021 HT - Geografi I/2 Lectures/Geosystem och landskapsutveckling - Hydrologi.pdf
```

Types are course info, lectures, readings, seminars and exercises, assignments and exams, linked videos, saved web
pages, my hand-ins, and other students' work. File names are `topic - title`. In `Overview.xlsx`, the sheet
**Material** has every file and online link, to sort and filter by course, type, topic, subject and keyword. The sheet
**Keywords** has one row per keyword and file: pick a word there to see everything about it across courses.

Names and topics chosen by hand are in `library/.cache/names.json`, by the first 8 characters of the file's SHA-256.
Change them there and build again. Files not listed get a tidied version of their own name.

Map data (shapefiles, geodatabases, rasters) only opens with all its parts and original names, so each exercise's map data is
kept together in one zip, `… (map data).zip`. Unzip it before opening it in a GIS program.

Only what opens without a login is saved. The rest stay as links in the overview, with the reason.

`library/` is rebuilt from scratch each time, so don't keep your own notes in it. `out/` is never changed.
