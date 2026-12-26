function block_now() {
  const xhr = new XMLHttpRequest();
  xhr.open("GET", "/CHUNKED/?" + "part=a&".repeat(12), false);
  xhr.send();
}
block_now();
