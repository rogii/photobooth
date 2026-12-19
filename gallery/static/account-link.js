// Copyright (C) 2026 Jonas Brehmer

"use strict";

const tokenField = document.getElementById("account-token");
if (tokenField && window.location.hash) {
    tokenField.value = window.location.hash.slice(1);
    window.history.replaceState(null, "", window.location.pathname);
}
