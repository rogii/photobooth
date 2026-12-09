"use strict";

const shareForm = document.getElementById("event-share");
if (shareForm) {
    shareForm.elements.token.value = window.location.hash.slice(1);
    window.history.replaceState(null, "", window.location.pathname);
    shareForm.requestSubmit();
}
