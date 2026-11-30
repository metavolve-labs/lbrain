The cl100k_base vocabulary of the tiktoken tokenizer (OpenAI, MIT licence), shipped so a first
build does not fetch it from the internet. The file name is the SHA-1 of its source URL, which is
how tiktoken names a cached copy:
  https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken
sha256: 223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7 (tiktoken checks this on load).

Shipped with the notice of the library it comes from: see LICENSE-tiktoken.txt beside this file
(MIT License, Copyright (c) 2022 OpenAI, Shantanu Jain), copied unchanged from tiktoken 0.12.0.
