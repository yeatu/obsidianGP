# SFRA memory inbox

This branch is an append-only request inbox for the dedicated SFRA memory writer. It is not the durable memory store; accepted records are written to the separate `sfra-memory` branch.

Only request envelopes under `memory-inbox/v1/requests/<request-id>.json` are consumed. The writer checks the exact pushed commit and accepts direct pushes only from the repository owner through the guarded workflow.
