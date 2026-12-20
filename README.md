# Beak

Beak lets you ask questions about a DuckDB database and see how the answer was put together. Open a file in the local browser, look through the tables, then ask a question in plain English. You can inspect the SQL before you run it.

Say you have a few days of weather readings. “Which station was warmest?” sounds straightforward. The station with the highest reading might have had the coldest mornings, too. Do you want the highest reading or the highest average?

That distinction is why Beak makes the decisions visible. By default, [Jev](https://typesafe.ai/) chooses from the tables, fields and operations available for your question. Beak assembles the SQL locally and asks Jev to check it against what you wrote. If a choice is ambiguous, Beak can ask you to settle it.

## Try it with four rows

You’ll need Python 3.11 or newer. From a [source checkout](https://github.com/arslnb/beak-duckdb), run this in a virtual environment.

```sh
python -m pip install .
```

If you have a DuckDB file already, skip the next block and use its path. Otherwise, run this once in Python in a directory without a `weather.duckdb` file.

```python
import duckdb

with duckdb.connect("weather.duckdb") as db:
    db.execute("CREATE TABLE readings(station VARCHAR, temperature_c INTEGER)")
    db.execute("""
        INSERT INTO readings VALUES
            ('Pier', 12), ('Pier', 18),
            ('Park', 16), ('Park', 16)
    """)
```

```sh
beak --db weather.duckdb
```

Open [127.0.0.1:7474](http://127.0.0.1:7474) and select `readings`. You can inspect the schema and preview rows **without a key**. The browser listens on loopback and the CLI opens your database read-only.

To ask a question, set `TYPESAFE_API_KEY` in your environment using a key from [TypeSafe](https://console.typesafe.ai/). Restart Beak if it’s already running. A question can generate several paid requests, even if you only ask for a plan.

Try this question in the browser or ask for the plan in your terminal.

```sh
beak --db weather.duckdb --plan-only "Show the average temperature in Celsius for each station, warmest first."
```

Here’s one plan Beak’s compiler produces for those choices.

```sql
SELECT "readings"."station", avg("readings"."temperature_c")
FROM "readings"
GROUP BY 1
ORDER BY 2 DESC
```

| Station | Average temperature |
| --- | ---: |
| Park | 16 °C |
| Pier | 15 °C |

Pier had the highest reading. Park was warmer on average. Try asking for the maximum instead and look for the change from `avg` to `max`.

Omit `--plan-only` to get a JSON report. If Beak asks for clarification, repeat your question with `--choose KEY=VALUE` using the key and an option from its reply. Each submission plans again. To run the exact SQL you reviewed, copy it into DuckDB.

## Use a connection you already have

```python
import beak
import duckdb

with duckdb.connect("weather.duckdb", read_only=True) as db:
    planner = beak.install(db)
    report = beak.run(db, planner, "How many readings are there?")

    if report["status"] == "ok":
        print(report["sql"])
        print(report["rows"])  # [(4,)]
    elif report["status"] == "clarify":
        print(report["message"], report["key"], report["options"])
    else:
        print(report["message"])
```

Pass `plan_only=True` to `beak.run` to inspect a plan, or `choices={key: value}` to answer a clarification. Provider failures can raise `beak.JevError`.

Call `beak.install` once, after creating your tables and selecting a schema. It takes a snapshot of the visible tables and views, including temporary ones. Start a fresh connection after changing the schema. The CLI takes `--schema NAME` if you keep your data outside the default schema.

You can also call Beak from SQL on the registered connection. Each statement below starts a separate request.

```sql
SELECT beak_plan('How many readings are there?');
SELECT beak_sql('How many readings are there?');
FROM beak_ask('How many readings are there?');
```

`beak_plan` returns JSON with the decision or clarification. `beak_sql` returns accepted SQL. `beak_ask` runs it. The last two raise an error if the plan is declined. Use a constant question. Passing a column to a Python model function can make a billable request for every row.

## Choose a mode in the Python CLI or playground

The Python CLI accepts `--mode` with a question. In the playground, choose a mode before running the question.

| Mode | What happens |
| --- | --- |
| `jev` | The default. Jev makes the decisions and Beak compiles them. |
| `openai` | OpenAI proposes SQL using the same schema. Beak validates it locally. |
| `auto` | Try Jev first. OpenAI can recover after a refusal or error. A clarification waits for your reply. |
| `compare` | Run both independently and compare the results in order. Include a sort order if you care about row order. |

OpenAI uses `OPENAI_API_KEY`. Set both keys for recovery or comparison. The CLI’s `--plan-only` flag and the Python `beak.install` interface use Jev.

## Run inside DuckDB without Python

The [native extension](https://github.com/arslnb/beak-duckdb/blob/main/NATIVE.md) is a separate C++ build. Follow the build guide for DuckDB **v2.0.1** and your platform. The Python package doesn’t install a native module. Use one registration method per database instance.

The native extension uses Jev exclusively. After loading it, run `SELECT beak_schema();` to inspect the active catalog offline, without a key. To ask a question, set `TYPESAFE_API_KEY` before starting DuckDB.

```sql
SELECT beak_plan('Show the average temperature in Celsius for each station, warmest first.');
```

If Beak asks for clarification, pass your choices as a JSON string in the optional second argument to `beak_plan`, `beak_sql` or `beak_ask`. Each call plans again and can incur charges. DuckDB can invoke `beak_ask` while binding a query, even during `PREPARE` or `EXPLAIN`.

The native compiler handles a single SELECT with joins, filters, date buckets, aggregations, sorting and limits. Use the Python planner for nested aggregations and window functions.

## What leaves your machine

- **Browsing and schema inspection** stay local. Inference sends your question, schema metadata, relationships and clarification choices to the selected provider. Names and values you type can be sensitive. Beak sends no result rows.
- **Jev** can also receive the current date, decision options and candidate SQL, including filter literals, at `api.typesafe.ai/v1/systemone`. The native extension never samples your rows for inference.
- **Python modes that use OpenAI** ask it to write SQL at `api.openai.com/v1/responses` with `store=false`.
- **Category matching** is off by default. The Python option `--category-index` samples up to 5,000 rows per text column locally. Matched labels can reach Jev through SQL. Adding `--category-menu` lets Jev see alternative labels too.

Check the provider’s data policy before sharing a schema.

## Limits worth knowing

The CLI, playground and `beak.run` enforce a limit of 2,000 rows, 100 columns and eight seconds of query execution. Model time is separate. SQL functions use the privileges and resource settings of the calling connection. The CLI disables DuckDB external access and automatic extension loading, so views that read external files may be unavailable.

Use a trusted database. Both planners handle up to 150 visible relations. An inferred join can still multiply rows and produce a plausible total. Check the join keys and grouping before relying on a report.

## License

Beak is [MIT licensed](https://github.com/arslnb/beak-duckdb/blob/main/LICENSE). The playground includes Inter under the [SIL Open Font License](https://github.com/arslnb/beak-duckdb/blob/main/beak/static/Inter-LICENSE.txt).
