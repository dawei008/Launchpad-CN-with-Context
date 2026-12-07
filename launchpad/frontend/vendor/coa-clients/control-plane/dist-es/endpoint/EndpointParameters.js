export const resolveClientEndpointParameters = (options) => {
    return Object.assign(options, {
        defaultSigningName: "",
    });
};
export const commonParams = {
    endpoint: { type: "builtInParams", name: "endpoint" },
};
