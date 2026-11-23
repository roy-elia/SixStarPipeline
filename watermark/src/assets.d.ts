/**
 * Media imported as a module rather than fetched from `public/`.
 *
 * Remotion's bundler treats these extensions as webpack asset modules, so an
 * import resolves to a URL the bundle serves itself. That matters here: the
 * renderer points `publicDir` at the per-run work directory so `staticFile()`
 * can reach the staged source video, which means anything the composition
 * needs *every* run would have to be copied in beside it. An import travels
 * with the bundle instead, and nothing has to remember to stage it.
 */
declare module "*.webm" {
  const src: string;
  export default src;
}
