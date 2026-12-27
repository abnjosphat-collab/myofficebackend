# Shared Python API

The reference intentionally starts with stable shared helpers. Domain route
contracts are described by their FastAPI OpenAPI operations and Pydantic models.

Cross-reference targets for names the shared helpers' docstrings cite but
autodoc does not itself document:

```{eval-rst}
.. module:: fastapi

.. exception:: HTTPException

   FastAPI's HTTP error exception, raised by the shared helpers below. The
   class itself lives in `fastapi`; this stub exists so cross-references
   resolve under the strict (`-W -n`) documentation build.

.. currentmodule:: app.db_helpers

.. class:: T

   Type variable for the row type returned by the query helpers.
```

## Database query helpers

```{eval-rst}
.. automodule:: app.db_helpers
   :members:
   :undoc-members:
   :show-inheritance:
```

## Serialization helpers

```{eval-rst}
.. automodule:: app.serialization
   :members:
   :undoc-members:
   :show-inheritance:
```

