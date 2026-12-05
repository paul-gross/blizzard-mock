# Authoring fixture documents

Fixture documents are YAML data in this checkout, not commands. The library under
[`env/`](env/) and [`starter/`](starter/) and the [JSON Schema](schema.json) are
checkout-relative assets; they are not installed as wheel data. Fixture application
is not available: `fixture list` and `fixture apply` remain stubs.

## Write and validate

Choose a kind and give the document `fixture: 1`, `kind`, and `name`. Use the
library examples and [schema](schema.json) for the accepted fields and shapes.
Models reject unknown fields, including nested fields. Configure your YAML editor
to associate a fixture with `fixtures/schema.json` for completion and validation,
or generate the same schema offline:

```sh
uv run blizzard-mock-data fixture schema > schema.json
```

The command requires no target or services. Schema validation checks document
shape, not references against an environment or whether a world can be applied.
The models in `src/blizzard_mock/mock_data/domain/fixture/models/` own the
implemented contract.

## Inputs to fixture processing

Strings can contain `${NAME}` placeholders. The parser replaces them only from
the explicit mapping its caller supplies; it does not read the ambient
environment. Missing names are refused with a source location. For example,
the library uses `BZ_FORGE_PORT` and `BZ_BASE_BRANCH`: supply both when parsing
files that reference them. No other expansion is performed.

The offline prefix transform takes a prefix and the complete set of supplied
documents. It rewrites declared identities and references to those declarations;
references to undeclared records remain unchanged. It does not rewrite arbitrary
text, forge identities, repository owners, or the reserved `self` reference.
The source documents remain reusable.

Time values include `now`, absolute timestamps, and relative offsets such as
`-3h`, `-2d4h`, `-2d+40m`, and `+40m`. Interpretation takes an explicit
instant, rather than consulting the clock. Filler declarations can generate
text, comment threads, usage, events, and transcripts. Generation takes
explicit seed, prefix, identity, field, and time inputs as appropriate: the
same inputs produce the same output. Transcript `then` turns follow generated
turns. The schema and fixture models define each filler's accepted shape.

Parsing, ordering, prefixing, time interpretation, and filler expansion are
offline building blocks. They do not resolve records against an environment,
plan or perform writes, or apply a fixture.
