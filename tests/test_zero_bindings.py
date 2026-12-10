"""Reproduction: records returned, none binds, nothing says so."""
import sys
from lbrain.search import Hit
from lbrain.serve import render_response

class Cfg:
    amp_budget_chars = 6000
    serve_chunk_chars = 700
    serve_admissibility = True
    gate_min_near = 3
    gate_density = 0.5
    serve_staleness = False
    core_memory_path = ""
    core_memory_chars = 0
    core_memory_serve = "never"
    amp_provenance = True

def hit(title, text):
    return Hit(rel_path=f"x/{title}.md", chunk_idx=0, text=text, title=title,
               score=0.9, doc_type="project", is_priority=False, mtime=0,
               heading_path="", evidence="", doc_date="")

def test_zero_bindings_says_so_plainly():
    hits = [hit("sibling", "the zebrafish quota for the harbour district was set at 924 tonnes for the season"),
            hit("cousin", "harbour district fishing quotas are reviewed each season by the board")]
    out = render_response(Cfg(), hits, "How many tonnes is the zebrafish quota for Kestrel Island?")
    print(out[:600])
    assert "no record" in out.lower() and "bind" in out.lower(), "nothing said no record binds"
