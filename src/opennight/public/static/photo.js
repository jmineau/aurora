/* Makes a chosen picture small enough to send: for observations.js and account.js. */
var PHOTO_BYTES = 3000000; // the server's limit (member.py)
// At most 2400 px on the long side, as a JPEG.  Drawing it again also drops
// what the camera wrote into the file: where, when and with which phone.
function shrinkPhoto(file, quality) {
  // Inside a promise: a browser without createImageBitmap throws here.
  return Promise.resolve().then(function () { return createImageBitmap(file); }).then(function (pic) {
    var scale = Math.min(1, 2400 / Math.max(pic.width, pic.height));
    var canvas = document.createElement("canvas");
    canvas.width = Math.round(pic.width * scale);
    canvas.height = Math.round(pic.height * scale);
    canvas.getContext("2d").drawImage(pic, 0, 0, canvas.width, canvas.height);
    pic.close();
    return new Promise(function (done) { canvas.toBlob(done, "image/jpeg", quality); });
  }, function () {
    throw new Error("That file could not be read as a picture.");
  }).then(function (blob) {
    if (blob && blob.size <= PHOTO_BYTES) return blob;
    // A noisy night sky compresses badly: once more, harder.
    if (blob && quality > 0.5) return shrinkPhoto(file, 0.5);
    throw new Error("That picture could not be made small enough.");
  });
}
