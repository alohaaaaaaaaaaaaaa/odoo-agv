/** Kanban cards are <article> with no tabindex; make Enter/Space work. */

function enhance(root) {
    for (const card of root.querySelectorAll(
        ".agv-kanban .o_kanban_record, .agv-exc-kanban .o_kanban_record"
    )) {
        if (card.dataset.agvKeyboard) {
            continue;
        }
        card.dataset.agvKeyboard = "1";
        card.setAttribute("tabindex", "0");
        card.setAttribute("role", "button");
        card.addEventListener("keydown", (ev) => {
            if (ev.key === "Enter" || ev.key === " ") {
                ev.preventDefault();
                card.click();
            }
        });
    }
}

if (document.body) {
    new MutationObserver(() => enhance(document)).observe(document.body, {
        childList: true,
        subtree: true,
    });
    enhance(document);
}
