(() => {
  const naira = new Intl.NumberFormat("en-NG", {
    style: "currency",
    currency: "NGN",
    maximumFractionDigits: 0,
  });

  const termLabels = {
    monthly: { period: "/ month", note: "Billed monthly" },
    six_months: { period: "/ 6 months", note: "Billed once every 6 months" },
    yearly: { period: "/ year", note: "Billed once a year" },
  };

  const buttons = document.querySelectorAll("[data-term]");
  const plans = document.querySelectorAll(".plan-card");

  function selectTerm(term) {
    buttons.forEach((button) => {
      const active = button.dataset.term === term;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });

    plans.forEach((card) => {
      const price = card.querySelector("[data-price-monthly]");
      if (!price) return;
      const kobo = Number(price.getAttribute("data-price-" + term) || 0);
      price.textContent = naira.format(kobo / 100);
      const period = card.querySelector("[data-period]");
      if (period) period.textContent = termLabels[term].period;
      const sub = card.querySelector("[data-price-sub]");
      if (sub) sub.textContent = termLabels[term].note;
      const input = card.querySelector("[data-term-input]");
      if (input) input.value = term;
    });
  }

  buttons.forEach((button) => {
    button.addEventListener("click", () => selectTerm(button.dataset.term));
  });

  const header = document.querySelector("[data-site-header]");
  const navToggle = header && header.querySelector(".nav-toggle");

  if (header && navToggle) {
    const setMenu = (open) => {
      header.classList.toggle("nav-open", open);
      navToggle.setAttribute("aria-expanded", open ? "true" : "false");
    };

    navToggle.addEventListener("click", () => {
      setMenu(navToggle.getAttribute("aria-expanded") !== "true");
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && header.classList.contains("nav-open")) {
        setMenu(false);
        navToggle.focus();
      }
    });

    window.addEventListener("resize", () => {
      if (window.innerWidth > 900) setMenu(false);
    });
  }

  // Tutorial rail: highlight the chapter currently in view.
const tutLinks = document.querySelectorAll("[data-tut-link]");
const tutChapters = document.querySelectorAll("[data-tut-chapter]");
if (tutLinks.length && tutChapters.length && "IntersectionObserver" in window) {
 const byId = new Map(
  Array.from(tutLinks).map((link) => [link.getAttribute("href"), link]),
 );
 const observer = new IntersectionObserver(
  (entries) => {
   entries.forEach((entry) => {
    if (!entry.isIntersecting) return;
    tutLinks.forEach((link) => link.classList.remove("active"));
    const link = byId.get("#" + entry.target.id);
    if (link) link.classList.add("active");
   });
  },
  { rootMargin: "-96px 0px -70% 0px" },
 );
 tutChapters.forEach((chapter) => observer.observe(chapter));
}

document.querySelectorAll("[data-copy]").forEach((button) => {
    button.addEventListener("click", async () => {
      const target = document.querySelector(button.dataset.copy);
      if (!target) return;
      const status = button.closest(".panel")
        ? button.closest(".panel").querySelector("[data-copy-status]")
        : null;
      const value = target.textContent.trim();

      try {
        await navigator.clipboard.writeText(value);
        if (status) status.textContent = "Copied to clipboard.";
        setTimeout(() => {
          if (status) status.textContent = "";
        }, 2000);
      } catch {
        const range = document.createRange();
        range.selectNodeContents(target);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        if (status) status.textContent = "Selected. Press Ctrl+C to copy.";
      }
    });
  });
})();
