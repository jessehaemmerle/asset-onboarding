# AssetIT fixtures

Built from the examples in the AssetIT Swagger documentation
(`https://eu.asset-it.atlas.devsamurai.com/api-docs/`, read on 2026-12-18, API version 1.0).

- `asset.json`: the documented `Asset` example, unchanged.
- `assets_page.json`: `AssetResults` (`limit`, `offset`, `total`, `values`) with variations of that
  example (string `modelId`, `null` everywhere, non-person `assignedTo`).
- `assets_search.json`: `GET /ast-forge/assets/search` returns a plain array.
- `models.json`, `categories.json`, `status.json`: plain arrays; the category hangs off the model.
- `error_404.json`: documented error envelope. `401`/`403` are documented as `text/html`.

`POST /ast-forge/v1/apikeys/authenticate` is documented as returning a JSON string (the token).

Real responses may differ from the documentation: parsers ignore unknown fields and accept `null`
anywhere. All names, tags and serial numbers here are made up.
