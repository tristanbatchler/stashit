import type { RequestHandler } from './$types';
import { googleLoginApiV1AuthGoogleGet } from '$lib/client';

export const GET: RequestHandler = async () => {
	const { data: googleRedirect, error, response } = await googleLoginApiV1AuthGoogleGet();

	if (!googleRedirect || error) {
		throw new Error(`Google login response did not contain a URL: ${error.detail}`);
	}
	// The API's cookie that ties this login to this browser
	const stateCookie = response?.headers.get('set-cookie');
	return new Response(null, {
		status: 302,
		headers: {
			location: googleRedirect.url,
			...(stateCookie ? { 'set-cookie': stateCookie } : {})
		}
	});
};