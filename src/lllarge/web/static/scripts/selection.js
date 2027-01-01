// Each upload plan belongs to one selection and one set of copy preferences.
const ui = id => document.getElementById(id);
let pickedPaths = [], planRevision = 0, copyBusy = false;

function clearCopySelection() {
  ++remoteRequest;
  remotePending = false;
  clearSources();
  state.dlOffset = state.remoteTotal = 0;
  state.selectedRemoteIds.clear();
  state.dlFilter = {album: null, year: null, media_type: null};
  for (const id of ["up-path", "dl-search", "dl-target"]) ui(id).value = "";
  ui("dl-tbody").replaceChildren();
  ui("dl-pages").replaceChildren();
  ui("dl-facets").replaceChildren(new Option("[[js:ui.all_files]]", ""));
  ui("new-upload").hidden = false;
  ui("new-download").hidden = true;
  ui("dir-seg").querySelector('[data-dir="upload"]').click();
  resetPlan();
  updateSelectionInfo();
}

function setBusy(button, busy) {
  button.disabled = busy;
  if (busy) button.setAttribute("aria-busy", "true");
  else button.removeAttribute("aria-busy");
}
function copyError(error) {
  const box = ui("copy-error");
  box.hidden = !error;
  if (!error) return;
  box.querySelector("span").textContent = error.status === 401
    ? "[[js:ui.sign_in_to_icloud_to_continue]]" : error.message;
  ui("copy-login").hidden = error.status !== 401;
}
async function copyAction(button, work) {
  if (copyBusy) return;
  copyBusy = true;
  copyError(null);
  setBusy(button, true);
  const panel = document.querySelector('[data-panel="new"]');
  panel.inert = true;
  try {
    await settingsWrites;
    await work();
  } catch (error) {
    copyError(error);
  } finally {
    setBusy(button, false);
    if (button === ui("btn-run-dryrun")) updateCheckButton();
    if (button === ui("btn-start-from-dryrun") && !state.lastDryRunJobId) button.disabled = true;
    panel.inert = false;
    copyBusy = false;
    updateSelectionInfo();
  }
}
