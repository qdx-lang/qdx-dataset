# qdx-dataset

Builds the [qdx](https://github.com/qdx-lang/qdx) supervised fine-tuning dataset
(`qdx_dataset.jsonl`, published as `qdx-lang/qdx-sft` on Hugging Face) from a qdx checkout.

```sh
nix build .#dataset                               # pinned qdx input from flake.lock
python3 build_dataset.py                          # clones qdx main, writes dist/
python3 build_dataset.py --qdx ../qdx             # existing checkout
python3 build_dataset.py --qdx ../qdx --no-verify # skip running curated examples
```

The output directory holds `train.jsonl`, `validation.jsonl`, `qdx_dataset.jsonl` (both splits)
and `README.md`, the Hugging Face dataset card. Each line is
`{"messages": [system, user, assistant], "category": ..., "source": ...}`, where `source` is the
qdx repo path the example came from. Whole source files go to one split (about 5% to validation),
so near-identical examples never cross between them.

The publish workflow rebuilds and uploads the whole directory when qdx pushes to `main`, when
this repo's builder changes on `main`, or when run by hand.

## Sources

| qdx path | Categories |
| --- | --- |
| `docs/content/<area>/*.md` (`learn`, `language`, `guides`, `library`, `tools`, `internals`, `project`) | `doc_qa`, `doc_predict`, `doc_codegen`, `doc_error_explain` |
| `docs/content/errors/*.md` | `doc_error_explain` (code → message and fix), `doc_error_lookup` (message → cause and fix) |
| `tasks/cases/**/*.case` (with `uses` libraries and `stdin`) | `case_predict`, `case_error_diagnosis`, `case_codegen` |
| `.qdx` files in `core`, `std`, `engine`, `examples`, `tasks`, `benches`, `compiler` | `src_fn_impl`, `src_write_test` |
| curated in `build_dataset.py`, run with `bootstrap/qdx` | `curated_contrastive`, `curated_qa` |

Every code example in the docs is followed by its checked result block
(`output`, `status`, `error` or `stops`), which becomes the expected answer.
`project/changelog.md` is skipped. Long sections are split at paragraph boundaries.

If the qdx docs or cases produce no examples, the build fails, since that
usually means the qdx repository layout changed and the parser needs updating.
