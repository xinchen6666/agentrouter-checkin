# Third-party notices

The original application code in agentrouter-checkin is licensed under MIT.
The notices below remain applicable to the incorporated work. Python dependencies
retain their own licenses; installing this application does not relicense them.
The source archives and wheels include this document and the bundled HTMX license.

## qizhuxu / anyrouter-cpa-plugin — MIT

Source: https://github.com/qizhuxu/anyrouter-cpa-plugin

The canonical JSL/acw WAF algorithm and its permutation/constants were ported from
`challenge.go` into `checkin_app/providers/waf/acw.py` through the local prototype.
`tests/fixtures/challenge_jsl.html` derives from the upstream
`testdata/challenge_jsl.html`. The challenge fixture is an offline regression
sample, not a claim of ownership over a third-party site's deployed challenge.

```text
MIT License

Copyright (c) 2026 qizhuxu

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## millylee / anyrouter-check-in — BSD-2-Clause

Source: https://github.com/millylee/anyrouter-check-in

The original AnyRouter protocol prototype explicitly aligned its login, self,
sign-in response fields and quota conversion with this implementation. The
production adapter evolved from that prototype. This notice is retained for
that derivation; the excluded local `poc/` and `reference/` trees are not shipped.

```text
BSD 2-Clause License

Copyright (c) 2025, Milly

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

## HTMX 2.0.11 — 0BSD

Source: https://github.com/bigskysoftware/htmx/tree/v2.0.11
Official npm package: https://registry.npmjs.org/htmx.org/2.0.11
Distribution: https://registry.npmjs.org/htmx.org/-/htmx.org-2.0.11.tgz

Pinned to 2.0.11 (not the 4.x line). The official npm archive was verified against
its registry SHA-512 SRI and SHA-1 shasum before copying `package/dist/htmx.min.js`
unchanged to `checkin_app/web/static/htmx.min.js` (52,182 bytes). The existing
`checkin_app/web/static/HTMX-LICENSE.txt` is byte-identical to `package/LICENSE`
and remains bundled; no CDN or online package lookup is required at runtime.

- npm archive SRI: `sha512-Thx/WtpeOQqSrqBCw/A1cwGJGg4UrVa3+sW0GmrM3p4gJgO89ecH4qtbnyzDDWFvBTqjnIMCgELTNt636dtamA==`
- npm archive SHA-1: `a85363c4c5af94cd634df04c4b83d06dd0e91aa7`
- bundled JavaScript SHA-256: `d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717`

```text
Zero-Clause BSD

Permission to use, copy, modify, and/or distribute this software for
any purpose with or without fee is hereby granted.

THE SOFTWARE IS PROVIDED “AS IS” AND THE AUTHOR DISCLAIMS ALL
WARRANTIES WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES
OF MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE
FOR ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY
DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN
AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT
OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
```

## Research-only sources

Other repositories examined during local protocol research are not assigned the
application's MIT license. In particular, an absent upstream license does not
grant redistribution rights. No such source tree is included in the published
package. Protocol observations and the GET logout compatibility choice do not
constitute an upstream guarantee of live behavior.
