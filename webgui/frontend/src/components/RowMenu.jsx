import React, { useEffect, useRef, useState } from "react";

// A compact "⋯" overflow for the actions on one row.
//
// WHY THIS EXISTS. "The products look bloated. Don't reduce functionality just
// the busyness of some of the menus."
//
// A list of five hosts was drawing two to three buttons PER ROW -- Reissue,
// Revoke, and sometimes Restore / Resume / Forget -- so ten to fifteen buttons
// competed for attention before the operator had decided which host they cared
// about. Every one of them acts on a single row, and all but one are rare.
//
// So they move behind one small control per row and nothing is removed. This is
// NOT the pattern that was complained about elsewhere ("it's not intuitive for
// the user to click Manage to see those options"): that was the only route to a
// feature, behind a word that named no action. A per-row overflow on a row the
// operator has already singled out is the ordinary place to look, and the item
// labels inside it are the same words that were on the buttons.
//
// Rendered inside a <label> row in places, so every click is stopped here:
// without that, opening the menu would also toggle the row's checkbox.
export default function RowMenu({ items, label = "⋯", title = "More actions for this row" }) {
  const [open, setOpen] = useState(false);
  const ref = useRef(null);

  useEffect(() => {
    if (!open) return undefined;
    const onDoc = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    const onKey = (e) => { if (e.key === "Escape") setOpen(false); };
    document.addEventListener("mousedown", onDoc);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", onDoc); document.removeEventListener("keydown", onKey); };
  }, [open]);

  const shown = (items || []).filter(Boolean);
  // NOTHING TO OFFER, NOTHING TO DRAW. A row whose every action is unavailable
  // (an SSH-only host, say) must not sprout a button that opens an empty box.
  if (shown.length === 0) return null;

  return (
    <span ref={ref} style={{ position: "relative", display: "inline-block" }}
          onClick={(e) => { e.preventDefault(); e.stopPropagation(); }}>
      <button type="button" className="btn ghost sm" aria-haspopup="menu" aria-expanded={open}
              title={title} onClick={() => setOpen((o) => !o)}>{label}</button>
      {open && (
        <div role="menu"
             style={{ position: "absolute", right: 0, top: "100%", zIndex: 40, marginTop: 4,
                      minWidth: 200, background: "var(--panel-2)", border: "1px solid var(--border)",
                      borderRadius: 8, padding: 4, boxShadow: "0 8px 24px rgba(0,0,0,0.35)" }}>
          {shown.map((it, i) => (
            <button key={i} type="button" role="menuitem" title={it.title} disabled={it.disabled}
                    onClick={(e) => { setOpen(false); it.onClick(e); }}
                    style={{ display: "block", width: "100%", textAlign: "left", border: "none",
                             background: "none", font: "inherit", padding: "7px 10px",
                             borderRadius: 6, cursor: it.disabled ? "default" : "pointer",
                             opacity: it.disabled ? 0.5 : 1,
                             color: it.danger ? "var(--red, #e05656)" : "inherit" }}>
              {it.label}
            </button>
          ))}
        </div>
      )}
    </span>
  );
}
