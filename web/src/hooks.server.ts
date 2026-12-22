import { getRequestEvent } from '$app/server';
import { client } from '$lib/client/client.gen';

// Pages are rendered here, so without this the API would see every visitor as this server: one
// address to ban, and one shared limit on guessing links and passwords.
client.interceptors.request.use((request) => {
	const event = getRequestEvent();

	request.headers.set(
		'x-forwarded-for',
		event.request.headers.get('x-forwarded-for') ?? event.getClientAddress()
	);

	const cookie = event.request.headers.get('cookie');
	if (cookie) request.headers.set('cookie', cookie);

	return request;
});
