# Third-Party Notices

PANTHER lays its own copies of a few source files over the programs that it builds. This
file names those that come from quinn and mvfst. PANTHER's own license is in
[LICENSE.md](LICENSE.md).

## quinn

- Origin: <https://github.com/quinn-rs/quinn>
- License: MIT OR Apache-2.0. PANTHER uses the files under the MIT license below.
- Copyright (c) 2018 The quinn Developers

The copies are in `panther/plugins/services/iut/quic/quinn/file_to_change/`, all changed:

| Copy | File in quinn | State it was taken from |
|------|---------------|-------------------------|
| `bb02a12a/client.rs` | `quinn/examples/client.rs` | commit `bb02a12a8435a7732a1d762783eeacbb7e50418e` |
| `0.11.2/lib.rs` | `quinn-proto/src/lib.rs` | version 0.11.2 |
| `quinn-0.11.3/lib.rs` | `quinn-proto/src/lib.rs` | version 0.11.3 |
| `rfc9000/lib.rs` | `quinn-proto/src/lib.rs` | version 0.9.0 |
| `lib.rs` | `quinn-proto/src/lib.rs` | version 0.7.0 |
| `Cargo.toml` | `quinn/Cargo.toml` | version 0.7.0 |
| `client.rs`, `rfc9000/client.rs` | `quinn/examples/client.rs` | not known |

Of these, the image of quinn uses the first one only.

## mvfst

- Origin: <https://github.com/facebook/mvfst>, commit
  `a34dc237104c6df3daca48afac51ca5777c5490e`
- License: MIT
- Copyright (c) Meta Platforms, Inc. and affiliates.

The copies are in `panther/plugins/services/iut/quic/mvfst/file_to_change/rfc9000/`:

| Copy | File in mvfst | Changed |
|------|---------------|---------|
| `QuicClientTransport.h` | `quic/client/QuicClientTransport.h` | yes |
| `QuicConstants.h` | `quic/QuicConstants.h` | yes |
| `echo/EchoClient.h` | `quic/samples/echo/EchoClient.h` | yes |
| `echo/EchoHandler.h` | `quic/samples/echo/EchoHandler.h` | no |
| `echo/EchoServer.h` | `quic/samples/echo/EchoServer.h` | yes |
| `echo/LogQuicStats.h` | `quic/samples/echo/LogQuicStats.h` | no |
| `echo/main.cpp` | `quic/samples/echo/main.cpp` | yes |

## MIT License

Both projects give this permission, each under its copyright line above:

> Permission is hereby granted, free of charge, to any person obtaining a copy of this
> software and associated documentation files (the "Software"), to deal in the Software
> without restriction, including without limitation the rights to use, copy, modify,
> merge, publish, distribute, sublicense, and/or sell copies of the Software, and to
> permit persons to whom the Software is furnished to do so, subject to the following
> conditions:
>
> The above copyright notice and this permission notice shall be included in all copies
> or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED,
> INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
> PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT
> HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF
> CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR
> THE USE OR OTHER DEALINGS IN THE SOFTWARE.
