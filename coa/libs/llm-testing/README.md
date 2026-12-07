# coa-llm-testing

Test support for the model-provider seam (`coa_common.llm`): `FakeOpenAIServer`, a real HTTP server on a loopback port that speaks the OpenAI-compatible wire format (chat with and without streaming, tool calls, usage chunks, error and time-out behaviours, embeddings), and `use_fake_provider`, which points a test process at it.

It is a workspace member so every package's unit tests can import `coa_llm_testing`. It is not a dependency of any service: no Dockerfile copies it and no Lambda bundle lists it.
