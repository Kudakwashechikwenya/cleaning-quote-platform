for (const button of document.querySelectorAll("[data-quote-draft]")) {
  const form = button.closest("form");
  const notes = form.elements.notes;
  const status = form.querySelector("[data-draft-status]");
  button.addEventListener("click", async () => {
    const original = notes.value;
    button.disabled = true;
    status.textContent = "Drafting…";
    try {
      const body = new URLSearchParams({
        notes: original,
        csrf_token: form.elements.csrf_token.value,
      });
      const response = await fetch(button.dataset.quoteDraft, { method: "POST", body });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error);
      if (notes.value !== original) {
        status.textContent = "Your notes changed while the draft was being prepared. Try again.";
        return;
      }
      notes.value = result.draft;
      notes.focus();
      status.textContent = "Review and edit this draft before sending.";
    } catch (error) {
      status.textContent = error.message || "Could not draft your request. Your notes are still here.";
    } finally {
      button.disabled = false;
    }
  });
}
