import { browser } from '$app/environment';
import type { CreateClientConfig } from '$lib/client/client.gen';

export const createClientConfig: CreateClientConfig = (config) => {
    return {
        ...config,
        baseUrl: browser ? '/' : process.env.API_BASE_URL
    };
}