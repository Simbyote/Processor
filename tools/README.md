# blockmap: block diagrams from the source

`blockmap.py` reads the source tree and writes one self-contained HTML page
(`docs/blockmap.html`) that draws every module or class as a block:
inputs on the left edge, outputs on the right, inouts marked `↔`.
Inside each block you see its sub-blocks and the work it does, wired net by net.
Standard library only; no install.

```sh
python3 tools/blockmap.py . -o docs/blockmap.html          # this repo
python3 tools/blockmap.py ../Processor ../Arithmetic_Logic_Unit ../GateSmith -o all.html   # several at once
python3 tools/blockmap.py . --json model.json              # also dump the parsed model
```

## What gets drawn

| Source | Block | Inside the block |
|---|---|---|
| Verilog / SystemVerilog module | ports on the frame, widths beside them | instances (click to open), one blue block per `always*` / `assign` / `task` showing the nets it reads (left) and drives (right), pill nodes for shared nets and tri-state buses |
| `.vh` include with `parameter`s | constants sheet | grouped values |
| Python class | constructor args and command methods in; Qt `Signal`s and value-returning methods out | objects it owns (`self.x = Class(...)`), `signal.connect(slot)` drawn as dashed blue wires |
| Python file | — | its classes and functions, with call links |
| C++ class / struct (headers) | `void` methods in, queries out | — |

The **project overview** shows who instantiates whom (HDL) and who imports whom (Python).

The datasheet panel on the right lists ports, parameters, FSM states found in
`typedef enum`s, internal signals, storage arrays, "used by", the header comment
and the source. Click a blue process block to see exactly the lines it covers.

Controls: drag to pan, scroll to zoom, double-click empty space to fit.
*Hide clk/rst* removes clock and reset wires (pins keep a `>` mark),
*Processes* hides the always/assign blocks to see pure structure,
*Net names* labels every wire. Hover a wire or a frame pin to trace the net.

## How it decides things (so you know its limits)

- It is a pattern-based reader, not an elaborator: parameters are not evaluated,
  `generate if` branches are all shown (tagged `gen`), and `generate for` instances
  appear once (tagged `gen for`).
- A net with several drivers, or any `inout` on it, becomes a pill node so a
  tri-state bus reads as a bus instead of a tangle.
- A process "drives" a net when the net is on the left of `=` / `<=` at the start
  of a statement; it "reads" every other net named in it.
- Ports of an instance whose module isn't found are guessed as inputs and greyed.

## Adding to it

Each parser returns plain dicts (the shape is documented near the top of
`blockmap.py`): `ports`, `children` (nodes with `pins`) and `edges`
(`a: [node, pin]` → `b: [node, pin]`, `"@"` meaning the block's own frame).
To support another language, write a `parse_xxx_file` that returns that shape and
call it from `build_project`. The page is `blockmap_viewer.html`; the generator
pastes the JSON into it.
