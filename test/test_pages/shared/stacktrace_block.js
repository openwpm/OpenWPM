// Several times MAX_FRAMES in stackDump/api.js.
const BLOCK_DEPTH = 200;

function block(how, depth = BLOCK_DEPTH) {
  if (depth > 0) {
    block(how, depth - 1);
  } else if (how === "alert") {
    alert("blocked");
  } else {
    const xhr = new XMLHttpRequest();
    xhr.open("GET", "/CHUNKED/?" + "part=a&".repeat(10), false);
    xhr.send();
  }
}
