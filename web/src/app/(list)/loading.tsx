// Only the list has a loading boundary: on /i/[id] a Suspense boundary would start streaming with status 200
// before the page could answer 404 for an unknown id.
export default function Loading() {
  return (
    <p className="loading" role="status">
      Loading investigations from the Sherlog API.
    </p>
  );
}
