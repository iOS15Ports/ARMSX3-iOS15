#pragma once

#include "Emu/RSX/Core/RSXRenderBackend.h"

#include <memory>
#include <string>

class MTLGSRender final : public rsx::render_backend
{
public:
	MTLGSRender(rsx::context* ctx, rsx::display_output* output) noexcept;
	~MTLGSRender() override;

	static bool prepare_layer(void* native_layer);

	void on_init() override;
	void on_shutdown() override;
	rsx::device_status check_device_status() const override;
	std::unique_ptr<rsx::context_resources> create_context_resources(rsx::context*) override { return std::make_unique<rsx::context_resources>(); }
	bool can_draw() const override { return false; }
	void emit_geometry(u32 sub_index) override;
	bool present_frame(const rsx::display_flip_info_t& info) override;
	std::string logical_id() const override { return "Metal"; }
	std::string configured_logical_id() const override;

private:
	bool present_buffer(u32 index);

	struct metal_state;
	std::unique_ptr<metal_state> m_metal;
};
