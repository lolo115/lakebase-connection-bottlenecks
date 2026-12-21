# Connection bottlenecks in Lakebase Postgres

Medium-ready Markdown for a three-part series on finding and fixing connection bottlenecks in
Lakebase Postgres: direct connections, the built-in pooler, and application pooling.

| # | Story | Tables |
|---|---|---|
| 1 | [Is it the database, or the connections?](stories/01-is-it-the-database-or-the-connections.md) | 4 |
| 2 | [Direct connections and the built-in pooler](stories/02-direct-connections-and-the-built-in-pooler.md) | 2 |
| 3 | [Application pooling, and choosing the right strategy](stories/03-application-pooling-and-choosing-the-right-strategy.md) | 5 |

## Layout

```
stories/          one Markdown file per Medium story, plus a .docx export of the same story
stories/images/   tables rendered as PNG (1400 px wide)
tables/           Markdown source of every table
tools/            render_tables.py: tables/*.md -> stories/images/*.png
```

Each story starts with YAML front matter (`title`, `tags`) read at import time. The first `# `
heading is the title shown on the page. Medium has no table support, so every table is an image
with descriptive alt text. The `.md` files are otherwise plain Markdown: `##` and `###` headings,
lists, inline code and fenced code blocks, all of which Medium supports.

## Updating a table

Edit `tables/<name>.md`, then re-render (requires `pip install playwright` and Google Chrome):

```sh
python tools/render_tables.py            # all tables
python tools/render_tables.py p1-symptoms
```

The script stops if a table is wider than the 700 px canvas, so text size stays the same across
images.

## Notes for publishing

* Medium keeps at most 5 tags (25 characters each).
* The part 3 title is 105 characters. That's fine on the page, but Medium's API title field
  stops at 100 characters, so the listing title is taken from the first heading.
* Cross-links between parts can be added once each story has its Medium URL.
